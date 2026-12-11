import asyncio
from collections import deque
from datetime import datetime, timedelta
import json
import os
import sqlite3
import discord
from discord.ext import commands
from dotenv import load_dotenv
from google import genai
from google.genai import types
from persona_config import SYSTEM_IDENTITY
from runtime_context import build_system_prompt

load_dotenv()


def _parse_int_env(name: str, default: int = 0) -> int:
  raw = os.getenv(name, str(default)).strip()
  try:
    return int(raw)
  except ValueError:
    return default


def _clean_model_name(value: str) -> str:
  cleaned = value.strip().strip('"').strip("'").strip()
  if cleaned.startswith("models/"):
    cleaned = cleaned[len("models/") :].strip()
  return cleaned


DISCORD_TOKEN = os.environ["DISCORD_TOKEN"].strip()
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
WELCOME_CHANNEL_ID = _parse_int_env("WELCOME_CHANNEL_ID", 0)
MOD_LOG_CHANNEL_ID = _parse_int_env("MOD_LOG_CHANNEL_ID", 0)
AI_CHANNEL_ID = _parse_int_env("AI_CHANNEL_ID", 0)
BOT_ENV = os.getenv("BOT_ENV", "development").strip()

RAW_MODEL = _clean_model_name(os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"))
MODEL_CANDIDATES = list(
    dict.fromkeys([
        m
        for m in [
            RAW_MODEL,
            "gemini-3.5-flash-lite",
            "gemini-3.8-flash",
            "gemini-2.5-flash-lite",
        ]
        if m
    ])
)

DB_PATH = "bot_data.db"
HISTORY_LIMIT = 5
STRIKE_LIMIT_FOR_MUTE = 4
AUTO_MUTE_MINUTES = 5


class Storage:

  def __init__(self, path: str):
    self.conn = sqlite3.connect(path)
    self._init_db()

  def _init_db(self):
    cur = self.conn.cursor()
    cur.execute("""
            CREATE TABLE IF NOT EXISTS banned_words (
                word TEXT PRIMARY KEY
            )
            """)
    cur.execute("""
            CREATE TABLE IF NOT EXISTS whitelist_users (
                user_id INTEGER PRIMARY KEY
            )
            """)
    cur.execute("""
            CREATE TABLE IF NOT EXISTS user_strikes (
                user_id INTEGER PRIMARY KEY,
                strikes INTEGER NOT NULL DEFAULT 0,
                reset_at TEXT
            )
            """)
    cur.execute("""
            CREATE TABLE IF NOT EXISTS violations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                matched_word TEXT NOT NULL,
                content TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TEXT NOT NULL
            )
            """)
    cur.execute("""
            CREATE TABLE IF NOT EXISTS job_posts (
                post_id TEXT PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                recruiter_id INTEGER NOT NULL,
                target_role_ids_json TEXT NOT NULL,
                required_role_ids_json TEXT NOT NULL,
                questions_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """)
    cur.execute("""
            CREATE TABLE IF NOT EXISTS job_applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id TEXT NOT NULL,
                guild_id INTEGER NOT NULL,
                applicant_id INTEGER NOT NULL,
                target_role_ids_json TEXT NOT NULL,
                answers_json TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TEXT NOT NULL
            )
            """)
    self.conn.commit()

  def add_banned_words(self, words: list[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in words:
      w = raw.strip().lower()
      if w and w not in seen:
        seen.add(w)
        cleaned.append(w)
    if not cleaned:
      return []
    cur = self.conn.cursor()
    cur.executemany(
        "INSERT OR IGNORE INTO banned_words (word) VALUES (?)",
        [(w,) for w in cleaned],
    )
    self.conn.commit()
    return cleaned

  def get_banned_words(self) -> list[str]:
    cur = self.conn.cursor()
    cur.execute("SELECT word FROM banned_words ORDER BY word ASC")
    return [row[0] for row in cur.fetchall()]

  def add_whitelist(self, user_id: int):
    cur = self.conn.cursor()
    cur.execute(
        "INSERT OR IGNORE INTO whitelist_users (user_id) VALUES (?)", (user_id,)
    )
    self.conn.commit()

  def is_whitelisted(self, user_id: int) -> bool:
    cur = self.conn.cursor()
    cur.execute("SELECT 1 FROM whitelist_users WHERE user_id = ?", (user_id,))
    return cur.fetchone() is not None

  def increment_strike(self, user_id: int) -> int:
    cur = self.conn.cursor()
    cur.execute(
        """
            INSERT INTO user_strikes (user_id, strikes) VALUES (?, 1)
            ON CONFLICT(user_id) DO UPDATE SET strikes = strikes + 1
            """,
        (user_id,),
    )
    self.conn.commit()
    return self.get_strikes(user_id)

  def decrement_strike(self, user_id: int) -> int:
    cur = self.conn.cursor()
    cur.execute(
        """
            INSERT INTO user_strikes (user_id, strikes) VALUES (?, 0)
            ON CONFLICT(user_id) DO UPDATE SET strikes = MAX(0, strikes - 1)
            """,
        (user_id,),
    )
    self.conn.commit()
    return self.get_strikes(user_id)

  def set_strike_reset_time(self, user_id: int, reset_iso: str | None):
    cur = self.conn.cursor()
    cur.execute(
        """
            INSERT INTO user_strikes (user_id, strikes, reset_at) VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET reset_at = ?
            """,
        (user_id, self.get_strikes(user_id), reset_iso, reset_iso),
    )
    self.conn.commit()

  def reset_strikes(self, user_id: int):
    cur = self.conn.cursor()
    cur.execute(
        """
            INSERT INTO user_strikes (user_id, strikes, reset_at) VALUES (?, 0, NULL)
            ON CONFLICT(user_id) DO UPDATE SET strikes = 0, reset_at = NULL
            """,
        (user_id,),
    )
    self.conn.commit()

  def get_strikes(self, user_id: int) -> int:
    cur = self.conn.cursor()
    cur.execute("SELECT strikes FROM user_strikes WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    return int(row[0]) if row else 0

  def get_pending_resets(self) -> list[tuple[int, str]]:
    cur = self.conn.cursor()
    cur.execute(
        "SELECT user_id, reset_at FROM user_strikes WHERE reset_at IS NOT NULL"
    )
    return [(int(r[0]), str(r[1])) for r in cur.fetchall()]

  def create_violation(
      self, user_id: int, channel_id: int, matched_word: str, content: str
  ) -> int:
    cur = self.conn.cursor()
    cur.execute(
        """
            INSERT INTO violations (user_id, channel_id, matched_word, content, status, created_at)
            VALUES (?, ?, ?, ?, 'pending', ?)
            """,
        (
            user_id,
            channel_id,
            matched_word,
            content,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )
    self.conn.commit()
    return int(cur.lastrowid)

  def update_violation_status(self, violation_id: int, status: str):
    cur = self.conn.cursor()
    cur.execute(
        "UPDATE violations SET status = ? WHERE id = ?", (status, violation_id)
    )
    self.conn.commit()

  def get_violation(self, violation_id: int):
    cur = self.conn.cursor()
    cur.execute(
        """
            SELECT id, user_id, channel_id, matched_word, content, status, created_at
            FROM violations WHERE id = ?
            """,
        (violation_id,),
    )
    return cur.fetchone()

  def save_job_post(
      self,
      post_id: str,
      guild_id: int,
      recruiter_id: int,
      target_role_ids_json: str,
      required_role_ids_json: str,
      questions_json: str,
  ):
    cur = self.conn.cursor()
    cur.execute(
        """
            INSERT OR REPLACE INTO job_posts
            (post_id, guild_id, recruiter_id, target_role_ids_json, required_role_ids_json, questions_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
        (
            post_id,
            guild_id,
            recruiter_id,
            target_role_ids_json,
            required_role_ids_json,
            questions_json,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )
    self.conn.commit()

  def get_job_post(self, post_id: str):
    cur = self.conn.cursor()
    cur.execute(
        """
            SELECT post_id, guild_id, recruiter_id, target_role_ids_json,
                   required_role_ids_json, questions_json, created_at
            FROM job_posts WHERE post_id = ?
            """,
        (post_id,),
    )
    return cur.fetchone()

  def create_application(
      self,
      post_id: str,
      guild_id: int,
      applicant_id: int,
      target_role_ids_json: str,
      answers_json: str,
  ) -> int:
    cur = self.conn.cursor()
    cur.execute(
        """
            INSERT INTO job_applications
            (post_id, guild_id, applicant_id, target_role_ids_json, answers_json, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?)
            """,
        (
            post_id,
            guild_id,
            applicant_id,
            target_role_ids_json,
            answers_json,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )
    self.conn.commit()
    return int(cur.lastrowid)

  def get_application(self, app_id: int):
    cur = self.conn.cursor()
    cur.execute(
        """
            SELECT id, post_id, guild_id, applicant_id, target_role_ids_json,
                   answers_json, status, created_at
            FROM job_applications WHERE id = ?
            """,
        (app_id,),
    )
    return cur.fetchone()

  def update_application_status(self, app_id: int, status: str):
    cur = self.conn.cursor()
    cur.execute(
        "UPDATE job_applications SET status = ? WHERE id = ?", (status, app_id)
    )
    self.conn.commit()


db = Storage(DB_PATH)
gemini_client = genai.Client(api_key=GEMINI_API_KEY)
recent_messages: dict[int, deque[str]] = {}
active_applicant_dms: set[int] = set()
scheduled_reset_tasks: dict[int, asyncio.Task] = {}


def schedule_strike_reset(user_id: int, delay_seconds: float):
  old_task = scheduled_reset_tasks.get(user_id)
  if old_task and not old_task.done():
    old_task.cancel()

  async def _reset_worker():
    try:
      if delay_seconds > 0:
        await asyncio.sleep(delay_seconds)
      db.reset_strikes(user_id)
      print(f"[STRIKE RESET] Đã làm mới bộ đếm từ cấm cho user {user_id}")
    except asyncio.CancelledError:
      pass
    finally:
      scheduled_reset_tasks.pop(user_id, None)

  scheduled_reset_tasks[user_id] = asyncio.create_task(_reset_worker())


def record_message(message: discord.Message):
  if message.author.bot:
    return
  buf = recent_messages.setdefault(
      message.channel.id, deque(maxlen=HISTORY_LIMIT)
  )
  text = message.content.strip() or "[Tin nhắn không có văn bản/đính kèm]"
  buf.append(f"**{message.author.display_name}**: {text}")


def find_banned_word(content: str, banned_words: list[str]) -> str | None:
  lowered = content.lower()
  for word in banned_words:
    if word in lowered:
      return word
  return None


async def ask_gemini_with_context(
    *,
    prompt: str,
    guild_name: str,
    channel_name: str,
    user_name: str,
    is_whitelisted: bool,
) -> str:
  sys_prompt = build_system_prompt(
      SYSTEM_IDENTITY,
      app_name="DiscordGuardAI",
      env=BOT_ENV,
      guild_name=guild_name,
      channel_name=channel_name,
      user_name=user_name,
      forbidden_count=len(db.get_banned_words()),
      is_whitelisted=is_whitelisted,
  )

  def _call() -> str:
    last_err: Exception | None = None
    for model_name in MODEL_CANDIDATES:
      try:
        res = gemini_client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=sys_prompt,
                temperature=0.7,
            ),
        )
        return (
            res.text
            or "Có lỗi xảy ra khi xử lý yêu cầu (view note: quá hạn phản hồi)"
        ).strip()
      except Exception as exc:
        last_err = exc
        print(f"[AI WARNING] Model '{model_name}' gặp lỗi: {exc}")
    raise RuntimeError(f"Tất cả model đều lỗi. Lỗi cuối: {last_err}")

  return await asyncio.to_thread(_call)


class SafeView(discord.ui.View):
  """View cơ sở bắt mọi ngoại lệ interaction để tránh lỗi không phản hồi kịp thời."""

  async def on_error(
      self,
      interaction: discord.Interaction,
      error: Exception,
      item: discord.ui.Item,
  ):
    print(f"[UI VIEW ERROR] {error}")
    msg = "Đã có lỗi xảy ra khi xử lý tương tác này."
    try:
      if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
      else:
        await interaction.response.send_message(msg, ephemeral=True)
    except Exception:
      pass


# --- VIEW XỬ LÝ VI PHẠM TỪ CẤM ---


class ViolationActionView(SafeView):
  """View persistent (timeout=None) để nút vẫn hoạt động sau khi restart bot."""

  def __init__(self):
    super().__init__(timeout=None)

  @staticmethod
  def _extract_violation_id(interaction: discord.Interaction) -> int | None:
    if not interaction.message or not interaction.message.embeds:
      return None
    footer_text = interaction.message.embeds[0].footer.text or ""
    for part in footer_text.split("|"):
      part = part.strip()
      if part.startswith("Violation ID:"):
        try:
          return int(part.split(":", 1)[1].strip())
        except ValueError:
          return None
    return None

  async def _has_mod_permission(self, interaction: discord.Interaction) -> bool:
    if isinstance(interaction.user, discord.Member):
      if (
          interaction.user.guild_permissions.manage_messages
          or interaction.user.guild_permissions.moderate_members
      ):
        return True
    await interaction.followup.send(
        "Chỉ staff có quyền quản lý tin nhắn / kiểm duyệt mới dùng được nút"
        " này.",
        ephemeral=True,
    )
    return False

  async def _refresh_embed(
      self,
      interaction: discord.Interaction,
      violation_id: int,
      status_label: str,
      color: discord.Color,
  ):
    row = db.get_violation(violation_id)
    if not row or not interaction.message or not interaction.message.embeds:
      return
    new_embed = interaction.message.embeds[0].copy()
    new_embed.color = color
    for idx, field in enumerate(new_embed.fields):
      if field.name == "Trạng thái xử lý":
        new_embed.set_field_at(
            idx, name="Trạng thái xử lý", value=status_label, inline=False
        )
        break
    await interaction.edit_original_response(embed=new_embed, view=self)

  @discord.ui.button(
      label="Gỡ vi phạm",
      style=discord.ButtonStyle.secondary,
      custom_id="mod_action:clear",
  )
  async def clear_violation(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    await interaction.response.defer()
    if not await self._has_mod_permission(interaction):
      return
    vid = self._extract_violation_id(interaction)
    if vid is None:
      await interaction.followup.send(
          "Không tìm thấy mã vi phạm.", ephemeral=True
      )
      return
    row = db.get_violation(vid)
    if row and row[5] != "cleared":
      db.decrement_strike(int(row[1]))
    db.update_violation_status(vid, "cleared")
    await self._refresh_embed(
        interaction, vid, "✅ Đã gỡ vi phạm", discord.Color.green()
    )

  @discord.ui.button(
      label="Đánh dấu vi phạm",
      style=discord.ButtonStyle.danger,
      custom_id="mod_action:confirm",
  )
  async def confirm_violation(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    await interaction.response.defer()
    if not await self._has_mod_permission(interaction):
      return
    vid = self._extract_violation_id(interaction)
    if vid is None:
      await interaction.followup.send(
          "Không tìm thấy mã vi phạm.", ephemeral=True
      )
      return
    db.update_violation_status(vid, "confirmed")
    await self._refresh_embed(
        interaction, vid, "🚨 Đã đánh dấu vi phạm", discord.Color.red()
    )

  @discord.ui.button(
      label="Đưa vào bảng trắng",
      style=discord.ButtonStyle.success,
      custom_id="mod_action:whitelist",
  )
  async def add_to_whitelist(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    await interaction.response.defer()
    if not await self._has_mod_permission(interaction):
      return
    vid = self._extract_violation_id(interaction)
    if vid is None:
      await interaction.followup.send(
          "Không tìm thấy mã vi phạm.", ephemeral=True
      )
      return
    row = db.get_violation(vid)
    if not row:
      await interaction.followup.send(
          "Không tìm thấy dữ liệu bản ghi.", ephemeral=True
      )
      return
    target_user_id = int(row[1])
    db.add_whitelist(target_user_id)
    db.reset_strikes(target_user_id)
    db.update_violation_status(vid, "whitelisted")
    await self._refresh_embed(
        interaction,
        vid,
        f"⚪ Đã đưa <@{target_user_id}> vào bảng trắng (miễn kiểm tra từ cấm)",
        discord.Color.blurple(),
    )


# --- HỆ THỐNG TUYỂN DỤNG (!employ) ---


class ApplicationReviewView(SafeView):
  """View persistent trên MOD_LOG_CHANNEL với 2 nút Phê duyệt và Từ chối."""

  def __init__(self):
    super().__init__(timeout=None)

  @staticmethod
  def _extract_app_id(interaction: discord.Interaction) -> int | None:
    if not interaction.message or not interaction.message.embeds:
      return None
    footer_text = interaction.message.embeds[0].footer.text or ""
    for part in footer_text.split("|"):
      part = part.strip()
      if part.startswith("Application ID:"):
        try:
          return int(part.split(":", 1)[1].strip())
        except ValueError:
          return None
    return None

  async def _has_mod_permission(self, interaction: discord.Interaction) -> bool:
    if isinstance(interaction.user, discord.Member):
      if (
          interaction.user.guild_permissions.manage_roles
          or interaction.user.guild_permissions.manage_messages
          or interaction.user.guild_permissions.administrator
      ):
        return True
    await interaction.followup.send(
        "Bạn không có quyền phê duyệt / từ chối hồ sơ ứng tuyển.",
        ephemeral=True,
    )
    return False

  @discord.ui.button(
      label="Phê duyệt",
      style=discord.ButtonStyle.success,
      custom_id="employ_review:approve",
  )
  async def approve_application(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    await interaction.response.defer()
    if not await self._has_mod_permission(interaction):
      return
    app_id = self._extract_app_id(interaction)
    if app_id is None:
      await interaction.followup.send(
          "Không tìm thấy mã đơn ứng tuyển.", ephemeral=True
      )
      return

    row = db.get_application(app_id)
    if not row:
      await interaction.followup.send(
          "Không tìm thấy dữ liệu đơn ứng tuyển.", ephemeral=True
      )
      return

    _, _, guild_id, applicant_id, target_role_ids_raw, _, _, _ = row
    target_role_ids: list[int] = json.loads(target_role_ids_raw)

    guild = bot.get_guild(int(guild_id))
    member = guild.get_member(int(applicant_id)) if guild else None
    assigned_names: list[str] = []

    if guild and member:
      roles_to_add = [
          r
          for rid in target_role_ids
          if (r := guild.get_role(int(rid))) is not None
      ]
      if roles_to_add:
        try:
          await member.add_roles(
              *roles_to_add, reason=f"Phê duyệt ứng tuyển bởi {interaction.user}"
          )
          assigned_names = [r.name for r in roles_to_add]
        except discord.Forbidden:
          pass

    db.update_application_status(app_id, "approved")

    if interaction.message and interaction.message.embeds:
      new_embed = interaction.message.embeds[0].copy()
      new_embed.color = discord.Color.green()
      for idx, field in enumerate(new_embed.fields):
        if field.name == "Trạng thái duyệt":
          new_embed.set_field_at(
              idx,
              name="Trạng thái duyệt",
              value=f"✅ Đã phê duyệt bởi {interaction.user.mention}",
              inline=False,
          )
          break
      for child in self.children:
        child.disabled = True
      await interaction.edit_original_response(embed=new_embed, view=self)

    try:
      user_obj = member or await bot.fetch_user(int(applicant_id))
      role_note = (
          f" và đã được cấp role: **{', '.join(assigned_names)}**"
          if assigned_names
          else ""
      )
      await user_obj.send(
          f"🎉 Đơn ứng tuyển của bạn tại **{guild.name if guild else guild_id}**"
          f" đã được **phê duyệt**{role_note}!"
      )
    except Exception:
      pass

  @discord.ui.button(
      label="Từ chối",
      style=discord.ButtonStyle.danger,
      custom_id="employ_review:reject",
  )
  async def reject_application(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    await interaction.response.defer()
    if not await self._has_mod_permission(interaction):
      return
    app_id = self._extract_app_id(interaction)
    if app_id is None:
      await interaction.followup.send(
          "Không tìm thấy mã đơn ứng tuyển.", ephemeral=True
      )
      return

    row = db.get_application(app_id)
    if not row:
      await interaction.followup.send(
          "Không tìm thấy dữ liệu đơn ứng tuyển.", ephemeral=True
      )
      return

    _, _, guild_id, applicant_id, _, _, _, _ = row
    db.update_application_status(app_id, "rejected")

    if interaction.message and interaction.message.embeds:
      new_embed = interaction.message.embeds[0].copy()
      new_embed.color = discord.Color.red()
      for idx, field in enumerate(new_embed.fields):
        if field.name == "Trạng thái duyệt":
          new_embed.set_field_at(
              idx,
              name="Trạng thái duyệt",
              value=f"❌ Đã từ chối bởi {interaction.user.mention}",
              inline=False,
          )
          break
      for child in self.children:
        child.disabled = True
      await interaction.edit_original_response(embed=new_embed, view=self)

    try:
      guild = bot.get_guild(int(guild_id))
      user_obj = await bot.fetch_user(int(applicant_id))
      await user_obj.send(
          f"Đơn ứng tuyển của bạn tại **{guild.name if guild else guild_id}**"
          " chưa được duyệt lần này. Cảm ơn bạn đã tham gia!"
      )
    except Exception:
      pass


class ApplyButtonView(SafeView):
  """View persistent gắn dưới Embed tuyển dụng để ứng viên bấm tham gia."""

  def __init__(self):
    super().__init__(timeout=None)

  @discord.ui.button(
      label="Ứng tuyển",
      style=discord.ButtonStyle.primary,
      custom_id="employ_apply_btn",
  )
  async def apply_now(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    # Phản hồi ngay < 3 giây để không bao giờ bị timeout trên client Discord
    await interaction.response.defer(ephemeral=True)

    if not interaction.message or not interaction.guild:
      await interaction.followup.send(
          "Không thể xác định bài tuyển dụng.", ephemeral=True
      )
      return

    post_id = str(interaction.message.id)
    job_row = db.get_job_post(post_id)
    if not job_row:
      await interaction.followup.send(
          "Bài tuyển dụng này không còn dữ liệu.", ephemeral=True
      )
      return

    (
        _,
        guild_id,
        _,
        target_role_ids_raw,
        required_role_ids_raw,
        questions_raw,
        _,
    ) = job_row
    target_role_ids: list[int] = json.loads(target_role_ids_raw)
    required_role_ids: list[int] = json.loads(required_role_ids_raw)
    questions: list[str] = json.loads(questions_raw)

    if required_role_ids and isinstance(interaction.user, discord.Member):
      member_role_ids = {r.id for r in interaction.user.roles}
      if not any(req_id in member_role_ids for req_id in required_role_ids):
        req_mentions = ", ".join(f"<@&{rid}>" for rid in required_role_ids)
        await interaction.followup.send(
            "Bạn cần có ít nhất một trong các role yêu cầu sau để ứng tuyển:"
            f" {req_mentions}",
            ephemeral=True,
        )
        return

    applicant = interaction.user
    if applicant.id in active_applicant_dms:
      await interaction.followup.send(
          "Bạn đang có một phiên ứng tuyển đang diễn ra trong DM.",
          ephemeral=True,
      )
      return

    try:
      dm_channel = await applicant.create_dm()
      await dm_channel.send(
          f"Bạn đã đăng ký ứng tuyển tại **{interaction.guild.name}**."
          f" Hãy trả lời lần lượt **{len(questions)}** câu hỏi dưới đây:"
      )
    except discord.Forbidden:
      await interaction.followup.send(
          "Bot không thể nhắn DM cho bạn. Hãy bật nhận tin nhắn từ thành viên"
          " trong server rồi thử lại.",
          ephemeral=True,
      )
      return

    await interaction.followup.send(
        "Bot đã gửi DM cho bạn để bắt đầu trả lời từng câu hỏi!",
        ephemeral=True,
    )

    active_applicant_dms.add(applicant.id)
    answers: list[tuple[str, str]] = []

    def _dm_check(m: discord.Message) -> bool:
      return (
          m.author.id == applicant.id
          and m.channel.id == dm_channel.id
          and not m.author.bot
      )

    try:
      for idx, q in enumerate(questions, start=1):
        await dm_channel.send(f"**Câu hỏi {idx}/{len(questions)}:** {q}")
        msg = await bot.wait_for("message", check=_dm_check, timeout=300.0)
        answers.append((q, msg.content.strip() or "[Không có nội dung]"))

      app_id = db.create_application(
          post_id=post_id,
          guild_id=int(guild_id),
          applicant_id=applicant.id,
          target_role_ids_json=json.dumps(target_role_ids),
          answers_json=json.dumps(answers, ensure_ascii=False),
      )

      guild = bot.get_guild(int(guild_id))
      log_channel = (
          guild.get_channel(MOD_LOG_CHANNEL_ID)
          if guild and MOD_LOG_CHANNEL_ID
          else None
      )

      if isinstance(log_channel, discord.TextChannel):
        target_mentions = (
            ", ".join(f"<@&{rid}>" for rid in target_role_ids)
            if target_role_ids
            else "Không chỉ định"
        )
        qa_lines: list[str] = []
        for idx, (q, ans) in enumerate(answers, start=1):
          qa_lines.append(f"**Câu {idx}:** {q}\n**Trả lời:** {ans}")
        qa_text = "\n\n".join(qa_lines)

        embed = discord.Embed(
            title="📋 Hồ sơ ứng tuyển mới",
            description=qa_text[:4000],
            color=discord.Color.blurple(),
            timestamp=datetime.now(),
        )
        embed.add_field(
            name="Ứng viên",
            value=f"{applicant.mention} (`{applicant}`)",
            inline=True,
        )
        embed.add_field(
            name="ID người dùng",
            value=f"`{applicant.id}`",
            inline=True,
        )
        embed.add_field(
            name="Vị trí ứng tuyển",
            value=target_mentions,
            inline=True,
        )
        embed.add_field(
            name="Trạng thái duyệt",
            value="⏳ Chờ phê duyệt",
            inline=False,
        )
        embed.set_footer(
            text=f"Application ID: {app_id} | User ID: {applicant.id}"
        )

        await log_channel.send(embed=embed, view=ApplicationReviewView())
        await dm_channel.send(
            "✅ Bạn đã hoàn tất tất cả câu hỏi! Hồ sơ của bạn đã được gửi tới"
            " kênh xét duyệt của staff."
        )
      else:
        await dm_channel.send(
            "⚠️ Đã lưu câu trả lời nhưng chưa cấu hình đúng"
            " `MOD_LOG_CHANNEL_ID` để gửi cho staff."
        )
    except asyncio.TimeoutError:
      await dm_channel.send(
          "⏰ Hết thời gian trả lời (5 phút). Bạn có thể bấm nút **Ứng tuyển**"
          " lại nếu muốn tiếp tục."
      )
    except Exception as exc:
      print(f"[EMPLOY APPLY ERROR] {exc}")
      await dm_channel.send("Đã xảy ra lỗi khi gửi hồ sơ ứng tuyển.")
    finally:
      active_applicant_dms.discard(applicant.id)


class EmployChannelSelectView(SafeView):
  """Bước 4 của !employ: chọn kênh trong server để đăng Embed tuyển dụng."""

  def __init__(
      self,
      recruiter: discord.Member,
      guild: discord.Guild,
      target_roles: list[discord.Role],
      required_roles: list[discord.Role],
      questions: list[str],
  ):
    super().__init__(timeout=180)
    self.recruiter = recruiter
    self.guild = guild
    self.target_roles = target_roles
    self.required_roles = required_roles
    self.questions = questions

    text_channels = guild.text_channels[:25]
    options = [
        discord.SelectOption(
            label=f"#{ch.name}"[:100],
            value=str(ch.id),
            description=(ch.category.name if ch.category else "Không danh mục")[
                :100
            ],
        )
        for ch in text_channels
    ]

    self.channel_select = discord.ui.Select(
        placeholder="Chọn kênh trong server để đăng tuyển...",
        min_values=1,
        max_values=1,
        options=options,
    )
    self.channel_select.callback = self._on_channel_chosen
    self.add_item(self.channel_select)

  async def _on_channel_chosen(self, interaction: discord.Interaction):
    await interaction.response.defer()
    if interaction.user.id != self.recruiter.id:
      await interaction.followup.send(
          "Chỉ người tạo đợt tuyển dụng mới chọn được kênh đăng.",
          ephemeral=True,
      )
      return

    channel_id = int(self.channel_select.values[0])
    target_channel = self.guild.get_channel(channel_id)
    if not isinstance(target_channel, discord.TextChannel):
      await interaction.followup.send(
          "Không tìm thấy kênh văn bản đã chọn.", ephemeral=True
      )
      return

    target_text = (
        ", ".join(r.mention for r in self.target_roles)
        if self.target_roles
        else "Không chỉ định"
    )
    req_text = (
        ", ".join(r.mention for r in self.required_roles)
        if self.required_roles
        else "Không yêu cầu role ban đầu"
    )

    embed = discord.Embed(
        title="📢 Tuyển dụng thành viên",
        description=(
            f"**Vị trí tuyển dụng:** {target_text}\n"
            f"**Yêu cầu role ban đầu:** {req_text}\n"
            f"**Số lượng câu hỏi:** {len(self.questions)} câu\n\n"
            "Bấm nút **Ứng tuyển** bên dưới, bot sẽ nhắn tin riêng (DM) để"
            " gửi từng câu hỏi cho bạn."
        ),
        color=discord.Color.gold(),
        timestamp=datetime.now(),
    )
    embed.set_footer(text=f"Đăng bởi {self.recruiter.display_name}")

    sent_msg = await target_channel.send(embed=embed, view=ApplyButtonView())

    db.save_job_post(
        post_id=str(sent_msg.id),
        guild_id=self.guild.id,
        recruiter_id=self.recruiter.id,
        target_role_ids_json=json.dumps([r.id for r in self.target_roles]),
        required_role_ids_json=json.dumps([r.id for r in self.required_roles]),
        questions_json=json.dumps(self.questions, ensure_ascii=False),
    )

    for child in self.children:
      child.disabled = True
    await interaction.edit_original_response(
        content=f"✅ Đã đăng bài tuyển dụng tại {target_channel.mention}!",
        view=self,
    )
    self.stop()


class EmployRequiredRoleView(SafeView):
  """Bước 2 của !employ: chọn role yêu cầu ban đầu hoặc bấm Skip."""

  def __init__(
      self,
      recruiter: discord.Member,
      guild: discord.Guild,
      target_roles: list[discord.Role],
  ):
    super().__init__(timeout=180)
    self.recruiter = recruiter
    self.guild = guild
    self.target_roles = target_roles

    role_select = discord.ui.RoleSelect(
        placeholder="Chọn role yêu cầu người ứng tuyển phải có...",
        min_values=1,
        max_values=10,
    )
    role_select.callback = self._on_required_role_selected
    self.add_item(role_select)

  async def _proceed_to_dm_questions(
      self,
      interaction: discord.Interaction,
      required_roles: list[discord.Role],
  ):
    for child in self.children:
      child.disabled = True

    req_label = (
        ", ".join(r.mention for r in required_roles)
        if required_roles
        else "Không yêu cầu role ban đầu"
    )
    await interaction.edit_original_response(
        content=f"Yêu cầu role: **{req_label}**. Bot đang nhắn DM cho bạn...",
        view=self,
    )
    self.stop()

    try:
      dm_channel = await self.recruiter.create_dm()
      await dm_channel.send("hãy nhập câu hỏi 1")
    except discord.Forbidden:
      await interaction.followup.send(
          f"{self.recruiter.mention} không mở được DM. Hãy bật DM và gõ lại"
          " `!employ`.",
          ephemeral=True,
      )
      return

    questions: list[str] = []

    def _recruiter_dm_check(m: discord.Message) -> bool:
      return (
          m.author.id == self.recruiter.id
          and m.channel.id == dm_channel.id
          and not m.author.bot
      )

    while True:
      try:
        msg = await bot.wait_for(
            "message", check=_recruiter_dm_check, timeout=300.0
        )
      except asyncio.TimeoutError:
        await dm_channel.send(
            "⏰ Hết thời gian nhập câu hỏi (5 phút). Hãy gõ `!employ` lại trong"
            " server nếu muốn tiếp tục."
        )
        return

      raw_text = msg.content.strip()
      if raw_text.lower() == "done":
        if not questions:
          await dm_channel.send("Bạn chưa nhập câu hỏi 1. hãy nhập câu hỏi 1")
          continue
        break

      if raw_text:
        questions.append(raw_text)
        next_num = len(questions) + 1
        await dm_channel.send(
            f"hãy nhập câu hỏi {next_num}, nhắn done để hoàn thành list câu hỏi"
        )

    if not self.guild.text_channels:
      await dm_channel.send("Server hiện không có kênh văn bản nào để đăng.")
      return

    channel_view = EmployChannelSelectView(
        recruiter=self.recruiter,
        guild=self.guild,
        target_roles=self.target_roles,
        required_roles=required_roles,
        questions=questions,
    )
    await dm_channel.send(
        f"Bạn muốn đăng bài tuyển dụng ở kênh nào trong **{self.guild.name}**?",
        view=channel_view,
    )

  async def _on_required_role_selected(self, interaction: discord.Interaction):
    await interaction.response.defer()
    if interaction.user.id != self.recruiter.id:
      await interaction.followup.send(
          "Chỉ người gõ `!employ` mới thao tác được bảng này.",
          ephemeral=True,
      )
      return
    selected = [r for r in interaction.values if isinstance(r, discord.Role)]
    await self._proceed_to_dm_questions(interaction, selected)

  @discord.ui.button(
      label="Skip",
      style=discord.ButtonStyle.secondary,
      row=1,
  )
  async def skip_required_role(
      self, interaction: discord.Interaction, button: discord.ui.Button
  ):
    await interaction.response.defer()
    if interaction.user.id != self.recruiter.id:
      await interaction.followup.send(
          "Chỉ người gõ `!employ` mới thao tác được nút này.",
          ephemeral=True,
      )
      return
    await self._proceed_to_dm_questions(interaction, [])


class EmployTargetRoleView(SafeView):
  """Bước 1 của !employ: chọn role vị trí tuyển dụng."""

  def __init__(self, recruiter: discord.Member, guild: discord.Guild):
    super().__init__(timeout=180)
    self.recruiter = recruiter
    self.guild = guild

    role_select = discord.ui.RoleSelect(
        placeholder="Chọn role vị trí muốn tuyển dụng...",
        min_values=1,
        max_values=10,
    )
    role_select.callback = self._on_target_role_selected
    self.add_item(role_select)

  async def _on_target_role_selected(self, interaction: discord.Interaction):
    await interaction.response.defer()
    if interaction.user.id != self.recruiter.id:
      await interaction.followup.send(
          "Chỉ người gõ `!employ` mới thao tác được bảng này.",
          ephemeral=True,
      )
      return

    target_roles = [
        r for r in interaction.values if isinstance(r, discord.Role)
    ]
    for child in self.children:
      child.disabled = True
    await interaction.edit_original_response(
        content=(
            "Đã chọn vị trí tuyển dụng:"
            f" {', '.join(r.mention for r in target_roles)}"
        ),
        view=self,
    )
    self.stop()

    req_embed = discord.Embed(
        title="Bước 2: Điều kiện role ứng tuyển",
        description="Chọn role yêu cầu người ứng tuyển phải có, hoặc bấm **Skip** nếu không yêu cầu.",
        color=discord.Color.blurple(),
    )
    req_view = EmployRequiredRoleView(
        recruiter=self.recruiter,
        guild=self.guild,
        target_roles=target_roles,
    )
    await interaction.followup.send(
        content="bạn yêu cầu người ứng tuyển phải có role nào",
        embed=req_embed,
        view=req_view,
    )


# --- BOT & LỆNH ---


class GuardBot(commands.Bot):

  def __init__(self):
    intents = discord.Intents.default()
    intents.message_content = True
    intents.members = True
    super().__init__(command_prefix="!", intents=intents)

  async def setup_hook(self):
    self.add_view(ViolationActionView())
    self.add_view(ApplyButtonView())
    self.add_view(ApplicationReviewView())

    now = datetime.now()
    for user_id, reset_iso in db.get_pending_resets():
      try:
        reset_dt = datetime.fromisoformat(reset_iso)
        remaining = (reset_dt - now).total_seconds()
        schedule_strike_reset(user_id, max(0.0, remaining))
      except ValueError:
        db.reset_strikes(user_id)

  async def on_ready(self):
    if self.user:
      print(
          f"[{BOT_ENV}] Bot đã online: {self.user} (ID: {self.user.id}) |"
          f" Prefix: ! | Models: {MODEL_CANDIDATES}"
      )


bot = GuardBot()


@bot.command(name="tucam")
@commands.guild_only()
@commands.has_permissions(manage_messages=True)
async def cmd_tucam(ctx: commands.Context, *, tu_cam: str = ""):
  if not tu_cam.strip():
    await ctx.reply(
        "Cách dùng: `!tucam từ1, từ2, cụm từ cấm 3` (ngăn cách bằng dấu phẩy"
        " `,`).",
        mention_author=False,
    )
    return

  added = db.add_banned_words(tu_cam.split(","))
  total = len(db.get_banned_words())
  if not added:
    await ctx.reply(
        "Không có từ hợp lệ nào được thêm. Hãy nhập các từ ngăn cách bằng dấu"
        " phẩy `,`.",
        mention_author=False,
    )
    return

  preview = ", ".join(f"`{w}`" for w in added[:20])
  extra = f" *(+{len(added) - 20} từ khác)*" if len(added) > 20 else ""
  await ctx.reply(
      f"Đã thêm **{len(added)}** từ cấm: {preview}{extra}\nTổng số từ cấm"
      f" hiện tại: **{total}**.",
      mention_author=False,
  )


@bot.command(name="kick")
@commands.guild_only()
@commands.has_permissions(kick_members=True)
async def cmd_kick(
    ctx: commands.Context,
    member: discord.Member,
    *,
    reason: str = "Không có lý do",
):
  if member.id == ctx.author.id:
    await ctx.reply("Bạn không thể tự kick chính mình.", mention_author=False)
    return
  if ctx.guild and member.top_role >= ctx.guild.me.top_role:
    await ctx.reply(
        "Role của thành viên này cao hơn hoặc bằng bot nên không thể kick.",
        mention_author=False,
    )
    return

  await member.kick(reason=reason)
  await ctx.reply(
      f"👢 Đã kick {member.mention} (`{member.id}`). Lý do: {reason}",
      mention_author=False,
  )


@bot.command(name="mute")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
async def cmd_mute(
    ctx: commands.Context,
    member: discord.Member,
    minutes: int = 10,
    *,
    reason: str = "Vi phạm quy định kênh chat",
):
  if minutes <= 0 or minutes > 40320:
    await ctx.reply(
        "Thời gian mute phải từ **1** đến **40320** phút (tối đa 28 ngày).",
        mention_author=False,
    )
    return
  if ctx.guild and member.top_role >= ctx.guild.me.top_role:
    await ctx.reply(
        "Role của thành viên này cao hơn hoặc bằng bot nên không thể mute.",
        mention_author=False,
    )
    return

  until = discord.utils.utcnow() + timedelta(minutes=minutes)
  await member.timeout(until, reason=reason)
  await ctx.reply(
      f"🔇 Đã mute {member.mention} trong **{minutes}** phút. Lý do: {reason}",
      mention_author=False,
  )


@bot.command(name="unmute")
@commands.guild_only()
@commands.has_permissions(moderate_members=True)
async def cmd_unmute(
    ctx: commands.Context,
    member: discord.Member,
    *,
    reason: str = "Gỡ mute sớm",
):
  await member.timeout(None, reason=reason)
  await ctx.reply(
      f"🔊 Đã unmute cho {member.mention}. Lý do: {reason}",
      mention_author=False,
  )


@bot.command(name="employ")
@commands.guild_only()
@commands.has_permissions(manage_roles=True)
async def cmd_employ(ctx: commands.Context):
  if not isinstance(ctx.author, discord.Member) or not ctx.guild:
    return
  embed = discord.Embed(
      title="Bước 1: Vị trí tuyển dụng",
      description="Chọn một hoặc nhiều role vị trí bạn muốn tuyển dụng bên dưới.",
      color=discord.Color.gold(),
  )
  view = EmployTargetRoleView(recruiter=ctx.author, guild=ctx.guild)
  await ctx.send(
      content="bạn muốn tuyển dụng vị trí nào",
      embed=embed,
      view=view,
  )


@cmd_tucam.error
@cmd_kick.error
@cmd_mute.error
@cmd_unmute.error
@cmd_employ.error
async def mod_commands_error(
    ctx: commands.Context, error: commands.CommandError
):
  if isinstance(error, commands.MissingPermissions):
    await ctx.reply(
        "Bạn không có đủ quyền để sử dụng lệnh này.",
        mention_author=False,
    )
  elif isinstance(error, commands.MemberNotFound):
    await ctx.reply(
        "Không tìm thấy thành viên này trong server.", mention_author=False
    )
  elif isinstance(error, commands.BadArgument):
    await ctx.reply(
        "Sai cú pháp tham số. Ví dụ: `!mute @user 5 lý do` hoặc `!kick @user"
        " lý do`.",
        mention_author=False,
    )
  elif isinstance(error, commands.Forbidden):
    await ctx.reply(
        "Bot thiếu quyền hoặc role của bot thấp hơn mục tiêu để thực hiện hành"
        " động.",
        mention_author=False,
    )


@bot.event
async def on_member_join(member: discord.Member):
  if WELCOME_CHANNEL_ID:
    channel = member.guild.get_channel(WELCOME_CHANNEL_ID)
    if isinstance(channel, discord.TextChannel):
      await channel.send(
          f"Chào mừng {member.mention} đã gia nhập **{member.guild.name}**!"
          " Hãy tìm tới các staff nếu bị lạc hoặc cần hỗ trợ."
      )


@bot.event
async def on_message(message: discord.Message):
  if message.author.bot:
    return

  if not message.guild:
    await bot.process_commands(message)
    return

  if message.content.startswith("!"):
    await bot.process_commands(message)
    return

  prev_lines = list(recent_messages.get(message.channel.id, []))

  # 1. Kiểm tra bảng trắng và lọc từ cấm
  if not db.is_whitelisted(message.author.id):
    banned_words = db.get_banned_words()
    matched = find_banned_word(message.content, banned_words)
    if matched:
      deleted_content = message.content.strip() or "[Không có nội dung chữ]"
      try:
        await message.delete()
      except discord.Forbidden:
        pass

      violation_id = db.create_violation(
          user_id=message.author.id,
          channel_id=message.channel.id,
          matched_word=matched,
          content=deleted_content,
      )
      current_strikes = db.increment_strike(message.author.id)
      auto_muted = False

      if (
          current_strikes >= STRIKE_LIMIT_FOR_MUTE
          and isinstance(message.author, discord.Member)
      ):
        try:
          until = discord.utils.utcnow() + timedelta(
              minutes=AUTO_MUTE_MINUTES
          )
          await message.author.timeout(
              until,
              reason=(
                  f"Đủ {STRIKE_LIMIT_FOR_MUTE} lần xóa từ cấm (không tính lần"
                  " được gỡ vi phạm)"
              ),
          )
          reset_at = (
              datetime.now() + timedelta(minutes=AUTO_MUTE_MINUTES)
          ).isoformat()
          db.set_strike_reset_time(message.author.id, reset_at)
          schedule_strike_reset(message.author.id, AUTO_MUTE_MINUTES * 60)
          auto_muted = True
        except discord.Forbidden:
          pass

      log_channel = (
          message.guild.get_channel(MOD_LOG_CHANNEL_ID)
          if MOD_LOG_CHANNEL_ID
          else None
      )
      if isinstance(log_channel, discord.TextChannel):
        context_block = (
            "\n".join(prev_lines)
            if prev_lines
            else "*Không có tin nhắn trước đó*"
        )
        embed = discord.Embed(
            title="Phát hiện & xóa tin nhắn chứa từ cấm",
            color=discord.Color.red() if auto_muted else discord.Color.orange(),
            timestamp=datetime.now(),
        )
        embed.add_field(
            name="Người nhắn",
            value=f"{message.author.mention} (`{message.author.id}`)",
            inline=True,
        )
        embed.add_field(
            name="Kênh", value=message.channel.mention, inline=True
        )
        embed.add_field(name="Từ cấm khớp", value=f"`{matched}`", inline=True)
        embed.add_field(
            name="Nội dung vi phạm",
            value=deleted_content[:1024],
            inline=False,
        )
        embed.add_field(
            name="Các câu thoại đằng trước",
            value=context_block[:1024],
            inline=False,
        )
        strike_info = (
            f"Đã mute {AUTO_MUTE_MINUTES} phút (làm mới bộ đếm sau"
            f" {AUTO_MUTE_MINUTES} phút)"
            if auto_muted
            else f"{current_strikes}/{STRIKE_LIMIT_FOR_MUTE}"
        )
        embed.add_field(
            name="Lần vi phạm chưa gỡ", value=strike_info, inline=True
        )
        embed.add_field(
            name="Trạng thái xử lý", value="⏳ Chờ xử lý", inline=True
        )
        embed.set_footer(
            text=f"Violation ID: {violation_id} | User ID: {message.author.id}"
        )

        await log_channel.send(embed=embed, view=ViolationActionView())

      try:
        notice = (
            f"{message.author.mention} đã đủ {STRIKE_LIMIT_FOR_MUTE} lần vi phạm"
            f" từ cấm (không tính lần được gỡ) nên bị mute"
            f" {AUTO_MUTE_MINUTES} phút; bộ đếm sẽ làm mới sau khi hết"
            f" {AUTO_MUTE_MINUTES} phút."
            if auto_muted
            else (
                f"{message.author.mention} tin nhắn của bạn đã bị xóa vì chứa"
                " từ nằm trong danh sách cấm"
                f" ({current_strikes}/{STRIKE_LIMIT_FOR_MUTE}), đội staff có thể"
                " xem xét và xử lý/gỡ vi phạm, xin lỗi vì sự bất tiện này."
            )
        )
        await message.channel.send(notice, delete_after=6)
      except discord.Forbidden:
        pass
      return

  record_message(message)

  # 2. Nhắn tin với AI khi được @mention, reply bot, hoặc nhắn trong AI_CHANNEL_ID
  is_ai_channel = AI_CHANNEL_ID and message.channel.id == AI_CHANNEL_ID
  is_mentioned = bool(bot.user and bot.user in message.mentions)
  is_reply_to_bot = bool(
      bot.user
      and message.reference is not None
      and isinstance(message.reference.resolved, discord.Message)
      and message.reference.resolved.author.id == bot.user.id
  )

  if is_ai_channel or is_mentioned or is_reply_to_bot:
    clean_prompt = message.content
    if bot.user:
      clean_prompt = clean_prompt.replace(
          f"<@{bot.user.id}>", ""
      ).replace(f"<@!{bot.user.id}>", "")
    clean_prompt = clean_prompt.strip()
    if not clean_prompt:
      clean_prompt = (
          "xin hỏi lại sau (note của view: hãy sửa lại cách dùng từ hoặc cung"
          " cấp thêm thông tin, ngữ cảnh để bot hiểu được vấn đề tốt hơn)"
      )

    async with message.channel.typing():
      try:
        reply = await ask_gemini_with_context(
            prompt=clean_prompt,
            guild_name=message.guild.name,
            channel_name=getattr(message.channel, "name", "dm"),
            user_name=message.author.display_name,
            is_whitelisted=db.is_whitelisted(message.author.id),
        )
      except Exception as exc:
        print(f"[AI ERROR] {exc}")
        reply = (
            "Hiện tại mình chưa thể phản hồi từ bộ xử lý AI, bạn thử lại sau"
            " ít phút nhé."
        )

    for i in range(0, len(reply), 1900):
      await message.reply(reply[i : i + 1900], mention_author=False)


if __name__ == "__main__":
  bot.run(DISCORD_TOKEN)




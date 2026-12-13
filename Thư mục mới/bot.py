import asyncio
from datetime import datetime, timedelta, timezone
import os
import re
import sqlite3
from typing import Optional

from aiohttp import web
import discord
from discord.ext import commands
from dotenv import load_dotenv
from google import genai
from google.genai import types

# ================= CẤU HÌNH MÔI TRƯỜNG =================
load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()

WELCOME_CHANNEL_ID = int(os.getenv("WELCOME_CHANNEL_ID", "0") or 0)
MOD_LOG_CHANNEL_ID = int(os.getenv("MOD_LOG_CHANNEL_ID", "0") or 0)
AI_CHANNEL_ID = int(os.getenv("AI_CHANNEL_ID", "0") or 0)
PORT = int(os.getenv("PORT", "10000") or 10000)

# Danh sách User ID toàn quyền (cách nhau bằng dấu phẩy trong .env / Render)
OWNER_IDS = {
    int(uid.strip())
    for uid in os.getenv("BOT_OWNER_IDS", "").split(",")
    if uid.strip().isdigit()
}

DB_PATH = "bot_data.db"
STRIKE_LIMIT = 3
MUTE_MINUTES = 5
STRIKE_RESET_HOURS = 24

# Khởi tạo Gemini Client
gemini_client = (
    genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
)

# ================= CƠ SỞ DỮ LIỆU SQLITE =================


def get_db() -> sqlite3.Connection:
  conn = sqlite3.connect(DB_PATH)
  conn.row_factory = sqlite3.Row
  return conn


def init_db() -> None:
  conn = get_db()
  cur = conn.cursor()

  cur.execute("""
        CREATE TABLE IF NOT EXISTS banned_words (
            word TEXT PRIMARY KEY,
            added_by INTEGER,
            created_at TEXT
        )
    """)

  cur.execute("""
        CREATE TABLE IF NOT EXISTS whitelist_users (
            user_id INTEGER PRIMARY KEY,
            added_by INTEGER,
            created_at TEXT
        )
    """)

  cur.execute("""
        CREATE TABLE IF NOT EXISTS user_strikes (
            guild_id INTEGER,
            user_id INTEGER,
            strikes INTEGER DEFAULT 0,
            reset_at TEXT,
            PRIMARY KEY (guild_id, user_id)
        )
    """)

  # Migration kiểm tra cột reset_at nếu database cũ chưa có
  cur.execute("PRAGMA table_info(user_strikes)")
  columns = [row["name"] for row in cur.fetchall()]
  if "reset_at" not in columns:
    cur.execute("ALTER TABLE user_strikes ADD COLUMN reset_at TEXT")

  cur.execute("""
        CREATE TABLE IF NOT EXISTS violations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER,
            user_id INTEGER,
            content TEXT,
            matched_word TEXT,
            created_at TEXT
        )
    """)

  cur.execute("""
        CREATE TABLE IF NOT EXISTS job_posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER,
            channel_id INTEGER,
            message_id INTEGER,
            title TEXT,
            description TEXT,
            created_by INTEGER,
            created_at TEXT
        )
    """)

  cur.execute("""
        CREATE TABLE IF NOT EXISTS job_applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER,
            user_id INTEGER,
            position TEXT,
            experience TEXT,
            availability TEXT,
            status TEXT DEFAULT 'pending',
            created_at TEXT
        )
    """)

  conn.commit()
  conn.close()


# ================= HÀM HỖ TRỢ QUYỀN & DỮ LIỆU =================


def is_owner(user_id: int) -> bool:
  return user_id in OWNER_IDS


def is_bot_admin(**perms):
  """Cho phép tài khoản trong BOT_OWNER_IDS dùng mọi lệnh,

  các tài khoản khác kiểm tra theo quyền Discord tương ứng.
  """
  predicate = commands.has_permissions(**perms).predicate

  async def check(ctx: commands.Context) -> bool:
    if is_owner(ctx.author.id):
      return True
    return await predicate(ctx)

  return commands.check(check)


def is_whitelisted(user_id: int) -> bool:
  if is_owner(user_id):
    return True
  conn = get_db()
  cur = conn.cursor()
  cur.execute("SELECT 1 FROM whitelist_users WHERE user_id = ?", (user_id,))
  row = cur.fetchone()
  conn.close()
  return row is not None


def get_banned_words() -> list[str]:
  conn = get_db()
  cur = conn.cursor()
  cur.execute("SELECT word FROM banned_words ORDER BY word ASC")
  words = [row["word"] for row in cur.fetchall()]
  conn.close()
  return words


def find_banned_word(content: str) -> Optional[str]:
  text = content.lower()
  for word in get_banned_words():
    pattern = r"(?<!\w)" + re.escape(word.lower()) + r"(?!\w)"
    if re.search(pattern, text):
      return word
  return None


def add_strike_and_get_count(
    guild_id: int, user_id: int, content: str, matched_word: str
) -> int:
  now = datetime.now(timezone.utc)
  new_reset = (now + timedelta(hours=STRIKE_RESET_HOURS)).isoformat()

  conn = get_db()
  cur = conn.cursor()

  cur.execute(
      """
        INSERT INTO violations (guild_id, user_id, content, matched_word, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
      (guild_id, user_id, content[:500], matched_word, now.isoformat()),
  )

  cur.execute(
      "SELECT strikes, reset_at FROM user_strikes WHERE guild_id = ? AND"
      " user_id = ?",
      (guild_id, user_id),
  )
  row = cur.fetchone()

  if row:
    current_strikes = row["strikes"] or 0
    reset_at_str = row["reset_at"]
    if reset_at_str:
      try:
        reset_dt = datetime.fromisoformat(reset_at_str)
        if now >= reset_dt:
          current_strikes = 0
      except ValueError:
        current_strikes = 0
    updated_strikes = current_strikes + 1
    cur.execute(
        """
            UPDATE user_strikes
            SET strikes = ?, reset_at = ?
            WHERE guild_id = ? AND user_id = ?
            """,
        (updated_strikes, new_reset, guild_id, user_id),
    )
  else:
    updated_strikes = 1
    cur.execute(
        """
            INSERT INTO user_strikes (guild_id, user_id, strikes, reset_at)
            VALUES (?, ?, ?, ?)
            """,
        (guild_id, user_id, updated_strikes, new_reset),
    )

  conn.commit()
  conn.close()
  return updated_strikes


def reset_user_strikes(guild_id: int, user_id: int) -> None:
  conn = get_db()
  cur = conn.cursor()
  cur.execute(
      "DELETE FROM user_strikes WHERE guild_id = ? AND user_id = ?",
      (guild_id, user_id),
  )
  conn.commit()
  conn.close()


async def send_mod_log(
    guild: discord.Guild, embed: discord.Embed
) -> Optional[discord.Message]:
  if not MOD_LOG_CHANNEL_ID:
    return None
  channel = guild.get_channel(MOD_LOG_CHANNEL_ID)
  if isinstance(channel, discord.TextChannel):
    try:
      return await channel.send(embed=embed)
    except discord.Forbidden:
      print("[WARN] Bot thiếu quyền gửi tin vào MOD_LOG_CHANNEL_ID.")
  return None


# ================= KHỞI TẠO BOT =================

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

# ================= UI AN TOÀN & LUỒNG TUYỂN DỤNG (!employ) =================


class SafeView(discord.ui.View):
  """View chống lỗi quá hạn 3 giây của Discord."""

  async def on_error(
      self,
      interaction: discord.Interaction,
      error: Exception,
      item: discord.ui.Item,
  ) -> None:
    print(f"[UI ERROR] {error}")
    msg = "⚠️ Đã xảy ra lỗi khi xử lý thao tác. Vui lòng thử lại."
    if interaction.response.is_done():
      await interaction.followup.send(msg, ephemeral=True)
    else:
      await interaction.response.send_message(msg, ephemeral=True)


class PositionSelect(discord.ui.Select):

  def __init__(self):
    options = [
        discord.SelectOption(
            label="Moderator (Kiểm duyệt viên)",
            value="Moderator",
            description="Quản lý chat và hỗ trợ thành viên",
        ),
        discord.SelectOption(
            label="Event Organizer (Tổ chức sự kiện)",
            value="Event Organizer",
            description="Lên ý tưởng và dẫn dắt mini-game",
        ),
        discord.SelectOption(
            label="Content / Media",
            value="Content / Media",
            description="Thiết kế hình ảnh, viết bài truyền thông",
        ),
        discord.SelectOption(
            label="Developer / Bot Support",
            value="Developer",
            description="Hỗ trợ kỹ thuật, bot và hệ thống server",
        ),
    ]
    super().__init__(
        placeholder="Chọn vị trí bạn muốn ứng tuyển...",
        min_values=1,
        max_values=1,
        options=options,
    )

  async def callback(self, interaction: discord.Interaction):
    # Gọi defer ngay lập tức để tránh lỗi "Ứng dụng không phản hồi kịp thời"
    await interaction.response.defer(ephemeral=True)

    values = interaction.data.get("values", [])
    chosen_position = values[0] if values else "Chưa xác định"
    user = interaction.user
    guild = interaction.guild

    if not guild:
      await interaction.followup.send(
          "Vui lòng thực hiện thao tác này trong server.", ephemeral=True
      )
      return

    try:
      dm_channel = await user.create_dm()
      await dm_channel.send(
          f"👋 Chào **{user.display_name}**, bạn đang ứng tuyển vị trí"
          f" **{chosen_position}** tại **{guild.name}**.\n**Câu hỏi 1/2:**"
          " Hãy mô tả ngắn gọn kinh nghiệm hoặc thế mạnh của bạn (trả lời"
          " trong 3 phút):"
      )
      await interaction.followup.send(
          "✅ Bot đã gửi tin nhắn riêng (DM) cho bạn. Vui lòng kiểm tra DM để"
          " hoàn tất hồ sơ!",
          ephemeral=True,
      )
    except discord.Forbidden:
      await interaction.followup.send(
          "❌ Bot không thể nhắn tin riêng cho bạn. Hãy bật **Allow direct"
          " messages from server members** trong cài đặt quyền riêng tư rồi"
          " thử lại!",
          ephemeral=True,
      )
      return

    def check_dm(m: discord.Message) -> bool:
      return m.author.id == user.id and isinstance(
          m.channel, discord.DMChannel
      )

    try:
      msg_exp = await bot.wait_for("message", timeout=180.0, check=check_dm)
      experience = msg_exp.content.strip()

      await dm_channel.send(
          "**Câu hỏi 2/2:** Thời gian online trung bình mỗi ngày và khung giờ"
          " hoạt động của bạn là khi nào?"
      )
      msg_avail = await bot.wait_for("message", timeout=180.0, check=check_dm)
      availability = msg_avail.content.strip()
    except asyncio.TimeoutError:
      await dm_channel.send(
          "⏰ Hết thời gian trả lời (3 phút). Bạn có thể bấm lại nút ứng"
          " tuyển trên server bất cứ lúc nào."
      )
      return

    now_str = datetime.now(timezone.utc).isoformat()
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
            INSERT INTO job_applications (guild_id, user_id, position, experience, availability, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?)
            """,
        (
            guild.id,
            user.id,
            chosen_position,
            experience[:1000],
            availability[:500],
            now_str,
        ),
    )
    app_id = cur.lastrowid
    conn.commit()
    conn.close()

    await dm_channel.send(
        f"🎉 Đã ghi nhận hồ sơ ứng tuyển **#{app_id}** cho vị trí"
        f" **{chosen_position}**! Ban quản trị sẽ xem xét và phản hồi sớm."
    )

    embed = discord.Embed(
        title=f"📋 Hồ sơ ứng tuyển mới #{app_id}",
        color=discord.Color.blue(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(
        name="Ứng viên", value=f"{user.mention} (`{user.id}`)", inline=True
    )
    embed.add_field(
        name="Vị trí ứng tuyển", value=f"**{chosen_position}**", inline=True
    )
    embed.add_field(
        name="Kinh nghiệm / Thế mạnh", value=experience[:1024], inline=False
    )
    embed.add_field(
        name="Thời gian hoạt động", value=availability[:1024], inline=False
    )
    await send_mod_log(guild, embed)


class EmployPanelView(SafeView):

  def __init__(self):
    super().__init__(timeout=None)
    self.add_item(PositionSelect())


# ================= XỬ LÝ AI GEMINI =================


async def ask_gemini(prompt: str, user_name: str) -> str:
  if not gemini_client:
    return "⚠️ Chưa cấu hình `GEMINI_API_KEY` nên tính năng AI tạm thời tắt."

  system_instruction = (
      "Bạn là trợ lý AI thân thiện, thông minh và ngắn gọn của máy chủ Discord."
      " Trả lời bằng tiếng Việt tự nhiên, rõ ràng, lịch sự và hữu ích."
  )
  full_prompt = f"Người dùng {user_name} hỏi: {prompt}"

  try:
    response = await asyncio.to_thread(
        gemini_client.models.generate_content,
        model=GEMINI_MODEL,
        contents=full_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=0.7,
            max_output_tokens=800,
        ),
    )
    text = (response.text or "").strip()
    return text if text else "Mình chưa nghĩ ra câu trả lời phù hợp, bạn hỏi lại nhé!"
  except Exception as e:
    print(f"[GEMINI ERROR] {e}")
    return "⚠️ AI đang bận hoặc gặp sự cố kết nối, bạn thử lại sau giây lát nhé."


# ================= SỰ KIỆN DISCORD =================


@bot.event
async def on_ready():
  bot.add_view(EmployPanelView())
  print(f"[BOT] Đã đăng nhập thành công: {bot.user} (ID: {bot.user.id})")
  if OWNER_IDS:
    print(f"[BOT] Danh sách Owner toàn quyền: {OWNER_IDS}")


@bot.event
async def on_member_join(member: discord.Member):
  if not WELCOME_CHANNEL_ID:
    return
  channel = member.guild.get_channel(WELCOME_CHANNEL_ID)
  if isinstance(channel, discord.TextChannel):
    embed = discord.Embed(
        title="👋 Chào mừng thành viên mới!",
        description=(
            f"Xin chào {member.mention} đã đến với **{member.guild.name}**!\n"
            "Chúc bạn có những phút giây vui vẻ tại server."
        ),
        color=discord.Color.green(),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    try:
      await channel.send(embed=embed)
    except discord.Forbidden:
      pass


@bot.event
async def on_message(message: discord.Message):
  if message.author.bot or not message.guild:
    return

  # Bỏ qua kiểm duyệt từ cấm nếu là Owner, Whitelist hoặc Admin server
  author_is_privileged = (
      is_whitelisted(message.author.id)
      or message.author.guild_permissions.administrator
  )

  # 1. Kiểm duyệt từ cấm (không chặn lệnh !tucam của người có quyền)
  if not author_is_privileged and not message.content.startswith("!tucam"):
    matched = find_banned_word(message.content)
    if matched:
      try:
        await message.delete()
      except discord.Forbidden:
        pass

      strikes = add_strike_and_get_count(
          message.guild.id, message.author.id, message.content, matched
      )

      warn_text = (
          f"⚠️ {message.author.mention}, tin nhắn của bạn chứa từ cấm và đã bị"
          f" xóa. (Cảnh cáo: **{strikes}/{STRIKE_LIMIT}**)"
      )

      if strikes >= STRIKE_LIMIT:
        try:
          until = datetime.now(timezone.utc) + timedelta(minutes=MUTE_MINUTES)
          await message.author.timeout(
              until, reason=f"Vượt quá {STRIKE_LIMIT} cảnh cáo từ cấm"
          )
          reset_user_strikes(message.guild.id, message.author.id)
          warn_text = (
              f"🔇 {message.author.mention} đã đạt **{STRIKE_LIMIT} cảnh cáo**"
              f" và bị tạm khóa mõm **{MUTE_MINUTES} phút**!"
          )
        except discord.Forbidden:
          warn_text += (
              "\n*(Bot thiếu quyền Moderate Members hoặc Role thấp hơn thành"
              " viên nên không thể auto-mute)*"
          )

      await message.channel.send(warn_text, delete_after=10)

      log_embed = discord.Embed(
          title="🚫 Phát hiện vi phạm từ cấm",
          color=discord.Color.orange(),
          timestamp=datetime.now(timezone.utc),
      )
      log_embed.add_field(
          name="Thành viên",
          value=f"{message.author.mention} (`{message.author.id}`)",
          inline=True,
      )
      log_embed.add_field(
          name="Kênh", value=message.channel.mention, inline=True
      )
      log_embed.add_field(
          name="Từ khóa khớp", value=f"`{matched}`", inline=True
      )
      log_embed.add_field(
          name="Số cảnh cáo", value=f"{strikes}/{STRIKE_LIMIT}", inline=True
      )
      log_embed.add_field(
          name="Nội dung", value=message.content[:500] or "(trống)", inline=False
      )
      await send_mod_log(message.guild, log_embed)
      return

  # 2. Xử lý các lệnh prefix (!)
  await bot.process_commands(message)

  # 3. Trò chuyện AI nếu nhắn trong AI_CHANNEL_ID hoặc tag bot (không phải lệnh !)
  if message.content.startswith("!"):
    return

  is_ai_channel = AI_CHANNEL_ID and message.channel.id == AI_CHANNEL_ID
  is_mentioned = bot.user is not None and bot.user in message.mentions

  if is_ai_channel or is_mentioned:
    clean_prompt = message.content
    if bot.user:
      clean_prompt = (
          clean_prompt.replace(f"<@{bot.user.id}>", "")
          .replace(f"<@!{bot.user.id}>", "")
          .strip()
      )
    if not clean_prompt:
      clean_prompt = "Xin chào!"

    async with message.channel.typing():
      reply = await ask_gemini(clean_prompt, message.author.display_name)
      for i in range(0, len(reply), 1900):
        await message.reply(reply[i : i + 1900], mention_author=False)


# ================= CÁC LỆNH QUẢN TRỊ & HỖ TRỢ =================


@bot.command(name="help")
async def help_command(ctx: commands.Context):
  embed = discord.Embed(
      title="📖 Danh sách lệnh của Bot",
      color=discord.Color.blurple(),
  )
  embed.add_field(
      name="🛡️ Quản trị viên (hoặc Owner)",
      value=(
          "`!tucam add <từ>` — Thêm từ cấm\n"
          "`!tucam del <từ>` — Xóa từ cấm\n"
          "`!tucam list` — Xem danh sách từ cấm\n"
          "`!whitelist add/del @user` — Miễn kiểm duyệt từ cấm\n"
          "`!kick @user [lý do]` — Kick thành viên khỏi server\n"
          "`!mute @user [phút] [lý do]` — Mute (timeout) thành viên\n"
          "`!unmute @user` — Gỡ mute thành viên\n"
          "`!resetstrike @user` — Xóa điểm cảnh cáo"
      ),
      inline=False,
  )
  embed.add_field(
      name="💼 Tuyển dụng & AI",
      value=(
          "`!employ` — Mở bảng đăng ký ứng tuyển vị trí trong server\n"
          "Nhắn tin tại kênh AI hoặc `@Bot <câu hỏi>` để trò chuyện với Gemini."
      ),
      inline=False,
  )
  await ctx.send(embed=embed)


@bot.command(name="tucam")
@is_bot_admin(manage_guild=True)
async def tucam_command(
    ctx: commands.Context, action: str = "list", *, word: str = ""
):
  action = action.lower().strip()
  word = word.lower().strip()

  if action == "list":
    words = get_banned_words()
    if not words:
      await ctx.send("📭 Danh sách từ cấm hiện đang trống.")
      return
    formatted = ", ".join(f"`{w}`" for w in words)
    await ctx.send(f"🚫 **Danh sách từ cấm ({len(words)}):**\n{formatted}")

  elif action in ("add", "them"):
    if not word:
      await ctx.send("❌ Vui lòng nhập từ cần cấm. Ví dụ: `!tucam add xau`")
      return
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO banned_words (word, added_by, created_at)"
        " VALUES (?, ?, ?)",
        (word, ctx.author.id, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()
    await ctx.send(f"✅ Đã thêm `{word}` vào danh sách từ cấm.")

  elif action in ("del", "remove", "xoa"):
    if not word:
      await ctx.send("❌ Vui lòng nhập từ cần xóa. Ví dụ: `!tucam del xau`")
      return
    conn = get_db()
    cur = conn.cursor()
    cur.execute("DELETE FROM banned_words WHERE word = ?", (word,))
    deleted = cur.rowcount
    conn.commit()
    conn.close()
    if deleted:
      await ctx.send(f"🗑️ Đã xóa `{word}` khỏi danh sách từ cấm.")
    else:
      await ctx.send(f"⚠️ Không tìm thấy từ `{word}` trong danh sách.")
  else:
    await ctx.send(
        "ℹ️ Cách dùng: `!tucam add <từ>` | `!tucam del <từ>` | `!tucam list`"
    )


@bot.command(name="whitelist")
@is_bot_admin(manage_guild=True)
async def whitelist_command(
    ctx: commands.Context, action: str, member: discord.Member
):
  action = action.lower().strip()
  conn = get_db()
  cur = conn.cursor()
  if action in ("add", "them"):
    cur.execute(
        "INSERT OR REPLACE INTO whitelist_users (user_id, added_by,"
        " created_at) VALUES (?, ?, ?)",
        (member.id, ctx.author.id, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()
    await ctx.send(f"✅ Đã thêm {member.mention} vào danh sách miễn kiểm duyệt.")
  elif action in ("del", "remove", "xoa"):
    cur.execute("DELETE FROM whitelist_users WHERE user_id = ?", (member.id,))
    conn.commit()
    conn.close()
    await ctx.send(f"🗑️ Đã xóa {member.mention} khỏi danh sách miễn kiểm duyệt.")
  else:
    conn.close()
    await ctx.send("ℹ️ Cách dùng: `!whitelist add @user` hoặc `!whitelist del @user`")


@bot.command(name="resetstrike")
@is_bot_admin(moderate_members=True)
async def resetstrike_command(ctx: commands.Context, member: discord.Member):
  reset_user_strikes(ctx.guild.id, member.id)
  await ctx.send(f"✅ Đã đặt lại toàn bộ điểm cảnh cáo cho {member.mention}.")


@bot.command(name="kick")
@is_bot_admin(kick_members=True)
async def kick_command(
    ctx: commands.Context,
    member: discord.Member,
    *,
    reason: str = "Vi phạm nội quy server",
):
  if member.id == ctx.author.id:
    await ctx.send("❌ Bạn không thể tự kick chính mình.")
    return
  if is_owner(member.id):
    await ctx.send("❌ Không thể kick tài khoản Owner của bot.")
    return
  if member.top_role >= ctx.guild.me.top_role:
    await ctx.send(
        "❌ Bot không thể kick thành viên có Role ngang hoặc cao hơn Role của"
        " bot."
    )
    return

  try:
    await member.kick(reason=f"Bởi {ctx.author} ({ctx.author.id}): {reason}")
    await ctx.send(f"👢 Đã kick **{member}** khỏi server. Lý do: *{reason}*")

    embed = discord.Embed(
        title="👢 Thành viên bị Kick",
        color=discord.Color.red(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(
        name="Đối tượng", value=f"{member} (`{member.id}`)", inline=True
    )
    embed.add_field(
        name="Người thực hiện", value=ctx.author.mention, inline=True
    )
    embed.add_field(name="Lý do", value=reason, inline=False)
    await send_mod_log(ctx.guild, embed)
  except discord.Forbidden:
    await ctx.send(
        "❌ Bot thiếu quyền **Kick Members** hoặc không đủ thứ bậc Role."
    )


@bot.command(name="mute")
@is_bot_admin(moderate_members=True)
async def mute_command(
    ctx: commands.Context,
    member: discord.Member,
    minutes: int = 5,
    *,
    reason: str = "Vi phạm nội quy server",
):
  if member.id == ctx.author.id:
    await ctx.send("❌ Bạn không thể tự mute chính mình.")
    return
  if is_owner(member.id):
    await ctx.send("❌ Không thể mute tài khoản Owner của bot.")
    return
  if member.top_role >= ctx.guild.me.top_role:
    await ctx.send(
        "❌ Bot không thể mute thành viên có Role ngang hoặc cao hơn Role của"
        " bot."
    )
    return

  minutes = max(1, min(minutes, 40320))  # Tối đa 28 ngày theo giới hạn Discord
  until = datetime.now(timezone.utc) + timedelta(minutes=minutes)

  try:
    await member.timeout(
        until, reason=f"Bởi {ctx.author} ({ctx.author.id}): {reason}"
    )
    await ctx.send(
        f"🔇 Đã mute {member.mention} trong **{minutes} phút**. Lý do:"
        f" *{reason}*"
    )

    embed = discord.Embed(
        title="🔇 Thành viên bị Mute",
        color=discord.Color.dark_orange(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(
        name="Đối tượng",
        value=f"{member.mention} (`{member.id}`)",
        inline=True,
    )
    embed.add_field(
        name="Người thực hiện", value=ctx.author.mention, inline=True
    )
    embed.add_field(name="Thời lượng", value=f"{minutes} phút", inline=True)
    embed.add_field(name="Lý do", value=reason, inline=False)
    await send_mod_log(ctx.guild, embed)
  except discord.Forbidden:
    await ctx.send(
        "❌ Bot thiếu quyền **Moderate Members** hoặc không đủ thứ bậc Role."
    )


@bot.command(name="unmute")
@is_bot_admin(moderate_members=True)
async def unmute_command(ctx: commands.Context, member: discord.Member):
  try:
    await member.timeout(None, reason=f"Gỡ mute bởi {ctx.author}")
    await ctx.send(f"🔊 Đã gỡ mute cho {member.mention}.")
  except discord.Forbidden:
    await ctx.send(
        "❌ Bot thiếu quyền **Moderate Members** hoặc không đủ thứ bậc Role."
    )


@bot.command(name="employ")
async def employ_command(ctx: commands.Context):
  embed = discord.Embed(
      title="💼 Tuyển Dụng Nhân Sự Server",
      description=(
          "Chọn vị trí bạn muốn ứng tuyển ở menu bên dưới.\n"
          "Bot sẽ gửi tin nhắn riêng (DM) gồm **2 câu hỏi ngắn** để hoàn"
          " tất hồ sơ."
      ),
      color=discord.Color.teal(),
  )
  await ctx.send(embed=embed, view=EmployPanelView())


# ================= XỬ LÝ LỖI LỆNH =================


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
  if isinstance(error, commands.CheckFailure):
    await ctx.send("⛔ Bạn không có quyền sử dụng lệnh này.")
  elif isinstance(error, commands.MemberNotFound):
    await ctx.send("❌ Không tìm thấy thành viên được nhắc tới.")
  elif isinstance(error, commands.MissingRequiredArgument):
    await ctx.send(
        "❌ Thiếu tham số lệnh. Gõ `!help` để xem hướng dẫn cú pháp."
    )
  elif isinstance(error, commands.CommandNotFound):
    return
  else:
    print(f"[CMD ERROR] {error}")


# ================= HEALTH SERVER (RENDER / UPTIMEROBOT) =================


async def health_handler(request: web.Request) -> web.Response:
  return web.Response(text="OK", status=200)


async def start_health_server() -> None:
  app = web.Application()
  app.router.add_get("/", health_handler)
  app.router.add_get("/health", health_handler)

  runner = web.AppRunner(app)
  await runner.setup()
  site = web.TCPSite(runner, "0.0.0.0", PORT)
  await site.start()
  print(f"[WEB] Health server đang lắng nghe tại cổng {PORT}")


# ================= ĐIỂM KHỞI CHẠY CHÍNH =================


async def main() -> None:
  if not DISCORD_TOKEN:
    raise RuntimeError("Thiếu biến môi trường DISCORD_TOKEN!")

  init_db()
  await start_health_server()

  async with bot:
    await bot.start(DISCORD_TOKEN)


if __name__ == "__main__":
  asyncio.run(main())

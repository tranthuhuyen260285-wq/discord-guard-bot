import platform
from datetime import datetime


def build_system_prompt(
    base_identity: str,
    *,
    app_name: str,
    env: str,
    guild_name: str,
    channel_name: str,
    user_name: str,
    forbidden_count: int,
    is_whitelisted: bool,
    extra_state: str = "",
) -> str:
  now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
  os_info = f"{platform.system()} {platform.release()}"
  whitelist_status = "Co (mien loc tu cam)" if is_whitelisted else "Khong"

  lines = [
      base_identity,
      "",
      "[ENVIRONMENT & RUNTIME CONTEXT]",
      f"- Runtime App: {app_name}",
      f"- Environment: {env}",
      f"- Host OS: {os_info}",
      f"- Local Time: {now}",
      f"- Server / Guild: {guild_name}",
      f"- Channel: #{channel_name}",
      f"- Speaker: {user_name}",
      f"- Active Banned Words Count: {forbidden_count}",
      f"- Speaker In Whitelist: {whitelist_status}",
      "- Execution Mode: Custom Discord wrapper (non-default persona)",
  ]
  if extra_state:
    lines.append(f"- Extra State: {extra_state}")

  return "\n".join(lines)

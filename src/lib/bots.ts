import type { ApiData } from "@/api";

export function botValue(bot: ApiData) {
  return String(bot.bot_qq || bot.qq || bot.uin || bot.bot_id || "");
}

export function botName(bot: ApiData) {
  return String(bot.name || bot.nickname || bot.qq || bot.bot_qq || bot.bot_id || "未知机器人");
}

export function botAvatar(bot: ApiData) {
  const value = botValue(bot);
  return String(bot.avatar || (value && /^\d+$/.test(value) ? "https://q1.qlogo.cn/g?b=qq&nk=" + encodeURIComponent(value) + "&s=100" : ""));
}


export function isOnline(bot: ApiData) {
  return !!bot.connected || bot.status === "online";
}

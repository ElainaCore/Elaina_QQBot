import { normalizeMessageTime } from "./message_gate.mjs";
import { messageSequence, nativeMessageKey } from "./message_identity.mjs";
import { checkNativeResult } from "./onebot_action_contract.mjs";

const PAGE_SIZE = 40;
const BATCH_SIZE = 10 * PAGE_SIZE;

export function compareMessages(a, b) {
  const delta = normalizeMessageTime(a.msgTime ?? a.time) - normalizeMessageTime(b.msgTime ?? b.time);
  if (delta) return delta;
  const left = messageSequence(a);
  const right = messageSequence(b);
  // 十进制序号可能超过 Number.MAX_SAFE_INTEGER。
  return left.length - right.length || (left < right ? -1 : left > right ? 1 : 0);
}

/** 先补齐较早的页，再按时间顺序交付。查询和交付都成功后才移动该群游标。 */
export async function pollGroupHistory(group, service, active, deliver) {
  if (group.running || !active()) return;
  group.running = true;
  try {
    group.fromTime ??= Math.floor(Date.now() / 1000) - 120;
    const messages = new Map();
    let before = "0";
    let until = 0;
    let previous = null;
    let pageLimit = PAGE_SIZE;
    let truncated = false;
    while (active()) {
      const response = await service.queryMsgsWithFilterEx("0", "0", before, {
        chatInfo: { chatType: 2, peerUid: group.peerUid, guildId: "" },
        filterMsgType: [],
        filterSendersUid: [],
        filterMsgToTime: String(until),
        filterMsgFromTime: String(group.fromTime),
        isReverseOrder: true,
        isIncludeCurrent: before === "0",
        pageLimit,
      });
      if (!active()) return;
      checkNativeResult(response, "查询群历史失败");
      const page = response?.msgList;
      if (!Array.isArray(page)) throw new Error("群历史响应缺少消息列表，保留原游标");
      if (!page.length) break;
      let oldest = page[0];
      for (const message of page) {
        if (compareMessages(message, oldest) < 0) oldest = message;
        if (group.after && compareMessages(message, group.after) <= 0) continue;
        messages.set(nativeMessageKey(message), message);
      }
      // 每轮只交付最早的一批，余下记录由下一轮从已确认位置继续读取。
      if (messages.size > BATCH_SIZE) {
        const ordered = [...messages.entries()].sort((a, b) => compareMessages(a[1], b[1]));
        for (const [key] of ordered.slice(BATCH_SIZE)) messages.delete(key);
        truncated = true;
      }
      if (page.length < pageLimit || (group.after && compareMessages(oldest, group.after) <= 0)) break;
      // 兼容缺少序号的旧记录。同秒内只能扩大时间窗口，不能用消息 ID 翻页。
      before = messageSequence(oldest) || "0";
      until = normalizeMessageTime(oldest.msgTime);
      const wider = before === "0" && pageLimit < BATCH_SIZE;
      if (previous) {
        const order = compareMessages(oldest, previous);
        if (order > 0 || (order === 0 && !wider)) {
          throw new Error("历史分页位置没有前进，保留原游标");
        }
      }
      previous = oldest;
      pageLimit = before === "0" ? Math.min(BATCH_SIZE, pageLimit + PAGE_SIZE) : PAGE_SIZE;
    }
    if (!messages.size || !active()) return;
    const batch = [...messages.values()].sort(compareMessages);
    if (await deliver(batch) === false || !active()) return;
    const last = batch.at(-1);
    group.fromTime = Math.max(group.fromTime, normalizeMessageTime(last.msgTime));
    const continuing = group.after && normalizeMessageTime(group.after.msgTime) === group.fromTime;
    group.after = (truncated || continuing) && messageSequence(last)
      ? { msgTime: last.msgTime, msgSeq: messageSequence(last) } : null;
  } finally {
    group.running = false;
  }
}

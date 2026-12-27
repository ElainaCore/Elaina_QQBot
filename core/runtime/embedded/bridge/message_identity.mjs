import { createHash } from "crypto";

function usableId(value) {
  const text = String(value ?? "").trim();
  return text && text !== "0" ? text : "";
}

/** 协议序号是正整数。用十进制文本传递，避免长序号在 JS 中丢失精度。 */
function firstSequence(sources, fields) {
  for (const source of sources) {
    if (!source) continue;
    for (const name of fields) {
      const value = String(source[name] ?? "").trim();
      if (/^[1-9]\d*$/.test(value)) return value;
    }
  }
  return "";
}

const sequenceFields = ["message_seq", "messageSeq", "msgSeq", "msg_seq"];
const protocolFields = ["real_seq", "realSeq", ...sequenceFields, "sequence", "seq"];

export function messageSequence(...sources) {
  return firstSequence(sources, protocolFields);
}

export function messageIdentity(messageId, ...sources) {
  const sequence = messageSequence(...sources) || 0;
  return {
    message_id: messageId, real_id: messageId,
    message_seq: firstSequence(sources, sequenceFields) || sequence, real_seq: sequence,
  };
}

function messagePeer(peerOrMessage = {}, fallbackChatType = 0, fallbackPeerUid = "") {
  return {
    chatType: Number(peerOrMessage?.chatType || fallbackChatType || 0),
    peerUid: String(peerOrMessage?.peerUid || peerOrMessage?.peerUin || fallbackPeerUid || ""),
  };
}

/** 生成线路层使用的稳定 OneBot 消息编号。 */
export function toOneBotMessageId(value, peerOrMessage = {}, fallbackChatType = 0, fallbackPeerUid = "") {
  const msgId = usableId(value) || String(value ?? "");
  const peer = messagePeer(peerOrMessage, fallbackChatType, fallbackPeerUid);
  const digest = createHash("md5").update(msgId + "|" + peer.chatType + "|" + peer.peerUid).digest();
  digest[0] &= 0x7f;
  return digest.readInt32BE(0);
}

/** 获取原生消息的稳定标识；缺少 msgId 时使用会话与序号组合兜底。 */
export function nativeMessageKey(message) {
  const nativeId = usableId(message?.msgId) || usableId(message?.messageId) || usableId(message?.msg_id);
  if (nativeId) return nativeId;
  return [
    "message",
    message?.chatType,
    message?.peerUid || message?.peerUin,
    message?.senderUid || message?.senderUin,
    messageSequence(message) || message?.clientSeq,
    message?.msgTime,
  ].map((item) => String(item ?? "")).join(":");
}

/** 从 QQ 引用元素中解析目标消息，并生成与目标事件一致的 OneBot 消息 ID。 */
export function resolveReplyReference(element, message) {
  const reply = element?.replyElement;
  if (!reply) return null;

  const recordId = usableId(reply.sourceMsgIdInRecords);
  const replyId = usableId(reply.replayMsgId || reply.replyMsgId);
  const sequence = firstSequence([reply], ["replayMsgSeq", "replyMsgSeq"]);
  const records = Array.isArray(message?.records) ? message.records : [];
  const record = records.find((item) => {
    const itemId = usableId(item?.msgId || item?.messageId);
    return (recordId && itemId === recordId) || (replyId && itemId === replyId);
  }) || records.find((item) => sequence && messageSequence(item) === sequence) || null;

  const nativeId = usableId(record?.msgId || record?.messageId) || replyId || recordId;
  const realSequence = messageSequence(record) || sequence;
  if (!nativeId && !realSequence) return null;

  const fallbackKey = [
    "reply",
    message?.chatType,
    message?.peerUid || message?.peerUin,
    reply?.senderUidStr || reply?.senderUin,
    realSequence,
  ].map((item) => String(item ?? "")).join(":");
  const key = nativeId || fallbackKey;
  return {
    messageId: toOneBotMessageId(key, message),
    nativeId,
    recordId,
    replyId,
    sequence: realSequence,
    clientSequence: usableId(reply?.replyMsgClientSeq || record?.clientSeq),
    record,
    senderUin: usableId(record?.senderUin) || usableId(reply?.senderUin || reply?.senderUinStr),
    senderUid: usableId(record?.senderUid) || usableId(reply?.senderUidStr),
    senderName: String(record?.sendMemberName || record?.sendNickName || ""),
    msgTime: usableId(record?.msgTime) || usableId(reply?.replyMsgTime),
    msgRandom: usableId(record?.msgRandom),
  };
}

function normalizeMessageTime(value) {
  const raw = Number(value);
  if (!Number.isFinite(raw) || raw <= 0) return 0;
  return raw > 1e10 ? Math.floor(raw / 1e3) : Math.floor(raw);
}

// 并发上报共享同一结果。只有成功的记录进入有界去重表，失败后可以重试。
export class MessageDelivery {
  constructor(limit) {
    this.limit = Math.max(1, Math.floor(Number(limit)));
    this.pending = new Map();
    this.seen = new Set();
  }

  async run(key, work) {
    if (key && this.seen.has(key)) return true;
    if (key && this.pending.has(key)) return this.pending.get(key);
    const result = Promise.resolve(work()).then((value) => {
      if (value === false) return false;
      if (key) {
        this.seen.add(key);
        if (this.seen.size > this.limit) this.seen.delete(this.seen.values().next().value);
      }
      return true;
    }).finally(() => this.pending.delete(key));
    if (key) this.pending.set(key, result);
    return result;
  }
}

export class IncomingMessageGate {
  constructor(startedAt = Math.floor(Date.now() / 1e3), maxSeen = 1000) {
    this.startedAt = Math.floor(Number(startedAt));
    this.delivery = new MessageDelivery(maxSeen);
  }

  inspect(msg, options = {}) {
    const isOnlineMessage = msg?.isOnlineMsg ?? msg?.is_online_msg ?? msg?.isOnline;
    const explicitlyOffline = isOnlineMessage === false || String(isOnlineMessage).toLowerCase() === "false";
    if (explicitlyOffline) return { accept: false, reason: "history" };

    const messageTime = normalizeMessageTime(
      msg?.msgTime ?? msg?.msg_time ?? msg?.messageTime ?? msg?.timestamp ?? msg?.time,
    );
    // onRecvMsg 是 QQNT 的实时推送入口；部分版本不带时间字段，不能
    // 因为字段缺失把整批实时消息过滤掉。历史轮询仍要求有效时间。
    if (!messageTime && isOnlineMessage !== true && options.live !== true) {
      return { accept: false, reason: "invalid_time" };
    }
    if (options.live !== true && isOnlineMessage !== true && messageTime > 0 && messageTime < this.startedAt) {
      return { accept: false, reason: "history" };
    }

    const messageId = String(msg?.msgId ?? msg?.msg_id ?? msg?.messageId ?? "").trim();
    if (!messageId || messageId === "0") return { accept: true, reason: "live" };
    const key = `${msg?.chatType || ""}:${msg?.peerUid || msg?.peerUin || ""}:${messageId}`;
    if (this.delivery.seen.has(key)) return { accept: false, reason: "duplicate" };
    return { accept: true, reason: "live", key };
  }
}

export { normalizeMessageTime };

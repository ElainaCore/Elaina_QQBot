import { memo, useEffect, useRef, useState } from "react";
import { isMarkdownText, MessageMarkdown, renderMentionText } from "@/components/message-markdown";
import * as Popover from "@radix-ui/react-popover";
import { ArrowLeft, Ellipsis, FileImage, FileText, MessageCircle, MessagesSquare, PencilLine, RefreshCw, Reply, Search, Send, Undo2, UserRound, UsersRound, X } from "lucide-react";
import { api, type ApiData } from "@/api";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { useAppDialog } from "@/components/ui/app-dialog";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { useToast } from "@/components/ui/toast";
import { Busy, errorMessage } from "@/features/shared";
import { cn } from "@/lib/utils";
import "@/styles/messages.css";

function LazyAvatar({ src, label, className }: { src: string; label: string; className?: string }) {
  const [sourceIndex, setSourceIndex] = useState(0);
  useEffect(() => setSourceIndex(0), [src]);
  const sources = [src, src.includes("thirdqq.qlogo.cn") ? src.replace("thirdqq.qlogo.cn", "q1.qlogo.cn") : ""].filter((value, index, list) => value && list.indexOf(value) === index);
  const currentSource = sources[sourceIndex] || "";
  return <div className={cn("grid shrink-0 place-items-center overflow-hidden rounded-full bg-muted text-xs font-semibold text-muted-foreground", className)}>
    {currentSource ? <img src={currentSource} alt="" loading="lazy" decoding="async" referrerPolicy="no-referrer" className="size-full object-cover" onError={() => setSourceIndex((current) => current + 1)} /> : <span>{String(label || "?").charAt(0)}</span>}
  </div>;
}

function chatDisplayName(chat: ApiData) {
  return String(chat.nickname || chat.group_name || chat.groupName || chat.name || chat.peerName || chat.chat_id || "未知会话");
}

function messageSenderId(message: ApiData) {
  const direct = message.user_id || message.sender_qq || message.sender_id;
  if (direct) return String(direct);
  if (typeof message.raw_message === "string" && message.raw_message) {
    try {
      const raw = JSON.parse(message.raw_message) as ApiData;
      const sender = raw?.sender as ApiData | undefined;
      return String(raw?.user_id || sender?.user_id || "");
    } catch {
      return "";
    }
  }
  return "";
}

function mentionMap(message: ApiData): Record<string, string> {
  const value = message.mentions;
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, string> : {};
}

// Embedded QQ uses data.content. Some OneBot adapters put the payload inside
// data.data or serialize the Markdown object as JSON.
function markdownSource(payload: unknown): string {
  let value = payload;
  for (let i = 0; i < 4; i++) {
    if (typeof value === "string") {
      if (!value.trimStart().startsWith("{")) return value;
      try {
        const parsed = JSON.parse(value);
        if (!parsed?.markdown && !parsed?.content && !parsed?.text) return value;
        value = parsed;
      } catch { return String(value); }
    } else if (value && typeof value === "object") {
      const data = value as ApiData;
      value = data.markdown || data.content || data.text || data.data;
    } else break;
  }
  return typeof value === "string" ? value : "";
}

function cqSegments(text: string): ApiData[] {
  const decode = (value: string) => value.replaceAll("&#44;", ",").replaceAll("&#91;", "[").replaceAll("&#93;", "]").replaceAll("&amp;", "&");
  const segments: ApiData[] = [];
  let offset = 0;
  for (const match of text.matchAll(/\[CQ:(\w+)(,[^\]]*)?\]/gi)) {
    if (match.index > offset) segments.push({ type: "text", data: { text: decode(text.slice(offset, match.index)) } });
    const fields = (match[2] || "").split(",").slice(1).map((pair) => {
      const index = pair.indexOf("=");
      return index < 0 ? [pair, ""] : [pair.slice(0, index), decode(pair.slice(index + 1))];
    });
    segments.push({ type: match[1].toLowerCase(), data: Object.fromEntries(fields) });
    offset = match.index + match[0].length;
  }
  if (offset < text.length) segments.push({ type: "text", data: { text: decode(text.slice(offset)) } });
  return segments;
}

function messageSegments(message: ApiData): ApiData[] {
  if (Array.isArray(message.message_segments) && message.message_segments.length) return message.message_segments;
  if (Array.isArray(message.message) && message.message.length) return message.message;
  let raw = message.raw_message || message.raw_response || message.raw_data;
  if (typeof raw === "string" && raw.trimStart().startsWith("{")) {
    try { raw = JSON.parse(raw); } catch { /* The raw message can also be plain text. */ }
  }
  if (Array.isArray(raw?.message) && raw.message.length) return raw.message;
  if (raw?.message?.type === "markdown") return [raw.message];
  const payload = message.markdown || raw?.markdown;
  if (payload) return [{ type: "markdown", data: payload }];
  const type = String(message.msg_type ?? raw?.msg_type ?? message.message_type ?? message.type ?? "").toLowerCase();
  if (type === "markdown" || type === "2") return [{ type: "markdown", data: message.data || message.content || raw?.content }];
  for (const value of [message.content, message.message, message.raw_content, raw?.message, raw?.raw_message, raw]) {
    if (typeof value === "string" && /\[CQ:markdown,/i.test(value)) return cqSegments(value);
  }
  if (typeof raw?.message === "string" && raw.message && !message.content) return [{ type: "text", data: { text: raw.message } }];
  return [];
}

function messageMentionIds(message: ApiData): string[] {
  const ids = new Set<string>();
  const collect = (text: string) => {
    for (const match of text.matchAll(/@!?(\d{4,12})(?!\d)|<qqbot-at-user\s+id=["'](\d{4,12})["']/gi)) ids.add(match[1] || match[2]);
  };
  for (const segment of messageSegments(message)) {
    const type = String(segment.type || "").toLowerCase();
    if (type === "markdown") collect(markdownSource(segment.data || segment));
    if (type !== "at") continue;
    const data = segment.data && typeof segment.data === "object" ? segment.data as ApiData : {};
    const target = String(data.qq || data.user_id || data.target || "");
    if (/^\d{4,12}$/.test(target)) ids.add(target);
  }
  collect(String(message.content || ""));
  return [...ids];
}

export const MessageContent = memo(function MessageContent({ message }: { message: ApiData }) {
  if (message.recalled) return <span>[消息已撤回]</span>;
  const names = mentionMap(message);
  const segments = messageSegments(message);
  const textContent = (text: string, key: number) => isMarkdownText(text)
    ? <MessageMarkdown key={key} content={text} mentions={names} />
    : <span key={key}>{renderMentionText(text, names)}</span>;
  if (!segments.length) return textContent(String(message.content || message.raw_content || message.message || "[空消息]"), 0);
  return <>{segments.map((segment, index) => {
    const type = String(segment.type || "").toLowerCase();
    const data = segment.data && typeof segment.data === "object" ? segment.data as ApiData : {};
    if (type === "text") return textContent(String(data.text ?? segment.text ?? (typeof segment.data === "string" ? segment.data : "")), index);
    if (type === "markdown") {
      const content = markdownSource(segment.data || segment);
      return content ? <MessageMarkdown key={index} content={content} mentions={names} /> : <span key={index}>[Markdown]</span>;
    }
    if (type === "at") {
      const target = String(data.qq || data.user_id || data.target || "");
      const nickname = String(data.name || names[target] || (target === "all" ? "全体成员" : target || "未知"));
      return <span key={index} className="qq-mention">@{nickname}</span>;
    }
    const labels: Record<string, string> = { image: "[图片]", record: "[语音]", video: "[视频]", file: "[文件]", face: "[表情]", forward: "[合并转发]", reply: "[回复]" };
    return <span key={index}>{Object.hasOwn(labels, type) ? labels[type] : type ? "[" + type + "]" : ""}</span>;
  })}</>;
});

function rawMessageText(message: ApiData): string {
  const raw = message.raw_message;
  if (typeof raw === "string" && raw) {
    try {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        const { raw_pb: _rawPb, ...event } = parsed as ApiData;
        return JSON.stringify(event, null, 2);
      }
      return JSON.stringify(parsed, null, 2);
    } catch { return raw; }
  }
  return JSON.stringify(raw ?? message, null, 2);
}

function rawPbInfo(message: ApiData): ApiData | null {
  let value = message.raw_pb;
  if (!value && typeof message.raw_message === "string" && message.raw_message) {
    try {
      const parsed = JSON.parse(message.raw_message) as ApiData;
      value = parsed?.raw_pb;
    } catch {
      value = null;
    }
  }
  if (typeof value === "string" && value) {
    return { format: "protobuf", encoding: "hex", byte_length: Math.ceil(value.length / 2), data: value };
  }
  return value && typeof value === "object" && !Array.isArray(value) ? value as ApiData : null;
}

function rawPbText(pb: ApiData): string {
  const value = String(pb.data || "");
  if (String(pb.encoding || "").toLowerCase() !== "hex") return value;
  return (value.replace(/\s+/g, "").match(/.{1,64}/g) || []).join("\n");
}

function quotedMessageSummary(message: ApiData): string {
  const segments = messageSegments(message);
  const markdown = segments.filter((item) => String(item.type).toLowerCase() === "markdown").map((item) => markdownSource(item.data || item)).join(" ");
  const text = String(markdown || message.content || message.raw_content || "").replace(/\s+/g, " ").trim();
  if (text) return text.length > 90 ? text.slice(0, 90) + "…" : text;
  const types = segments.map((segment) => String(segment.type || "")).filter((type) => type && type !== "reply");
  const labels: Record<string, string> = { image: "[图片]", record: "[语音]", video: "[视频]", file: "[文件]" };
  return types.length ? types.map((type) => labels[type] || "[" + type + "]").join(" ") : "[消息]";
}

function MessageActions({ message, recalling, onQuote, onRecall, onInspect }: {
  message: ApiData;
  recalling: boolean;
  onQuote: () => void;
  onRecall: () => void;
  onInspect: () => void;
}) {
  const actionable = Boolean(message.message_id) && !message.recalled;
  return <Popover.Root>
    <Popover.Trigger className="messages-more" aria-label="消息操作" title="消息操作">
      <Ellipsis size={17} />
    </Popover.Trigger>
    <Popover.Portal>
      <Popover.Content className="messages-menu" sideOffset={5} collisionPadding={8} aria-label="消息操作">
        {actionable && <Popover.Close onClick={onQuote}><Reply />引用此消息</Popover.Close>}
        <Popover.Close onClick={onInspect}><FileText />查看原始内容</Popover.Close>
        {actionable && <Popover.Close className="text-destructive" disabled={recalling} onClick={onRecall}>
          <Undo2 />{recalling ? "撤回中…" : "撤回此消息"}
        </Popover.Close>}
      </Popover.Content>
    </Popover.Portal>
  </Popover.Root>;
}

type ConversationDraft = {
  text: string;
  image: File | null;
  type: "text" | "media";
  quote: ApiData | null;
};

const emptyDraft: ConversationDraft = { text: "", image: null, type: "text", quote: null };

export function MessagesPage({
  bots,
  selectedBot: bot,
  botsLoading,
  onRefreshBots,
}: {
  bots: ApiData[];
  selectedBot: string;
  botsLoading: boolean;
  onRefreshBots: () => void;
}) {
  const dialog = useAppDialog();
  const toast = useToast();
  const [chatType, setChatType] = useState<"group" | "user">("group");
  const [search, setSearch] = useState("");
  const [chats, setChats] = useState<ApiData[]>([]);
  const [selected, setSelected] = useState<ApiData | null>(null);
  const [history, setHistory] = useState<ApiData[]>([]);
  // Keep the composer local to its recipient when the list and conversation share a screen.
  const [drafts, setDrafts] = useState<Record<string, ConversationDraft>>({});
  const draftKey = [bot || selected?.bot_qq, chatType, selected?.chat_id].join("/");
  const currentDraft = drafts[draftKey] || emptyDraft;
  const { text: draft, image, type: messageType, quote: quotedMessage } = currentDraft;
  const updateDraft = (fields: Partial<ConversationDraft>) => {
    setDrafts((current) => ({ ...current, [draftKey]: { ...(current[draftKey] || emptyDraft), ...fields } }));
  };
  const [sending, setSending] = useState(false);
  const [loading, setLoading] = useState(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState(false);
  const [chatsError, setChatsError] = useState(false);
  const [recallStatus, setRecallStatus] = useState<Record<string, string>>({});
  const [rawMessage, setRawMessage] = useState<ApiData | null>(null);
  const historyViewportRef = useRef<HTMLDivElement>(null);
  const imageInputRef = useRef<HTMLInputElement>(null);
  const draftRef = useRef<HTMLTextAreaElement>(null);
  const chatsRequest = useRef(0);
  const historyRequest = useRef(0);
  const shouldScrollToBottomRef = useRef(false);

  const avatarUrl = (chat: ApiData) => {
    const id = String(chat.chat_id || "");
    if (!id) return "";
    return chatType === "group"
      ? `https://p.qlogo.cn/gh/${id}/${id}/100/`
      : `https://q1.qlogo.cn/g?b=qq&nk=${id}&s=100`;
  };

  const loadChats = async (query = search) => {
    const request = ++chatsRequest.current;
    setLoading(true);
    setChatsError(false);
    try {
      const data = await api<ApiData>("/api/message/chats", {
        method: "POST",
        body: JSON.stringify({ bot_qq: bot, type: chatType, search: query, page: 1, page_size: 1000 }),
      });
      if (request !== chatsRequest.current) return;
      const items: ApiData[] = Array.isArray(data.data?.chats) ? data.data.chats : [];
      setChats(items);
      setSelected((current) => current && (items.find((chat) => chat.chat_id === current.chat_id && chat.bot_qq === current.bot_qq) || current));
    } catch (error) {
      if (request !== chatsRequest.current) return;
      setChatsError(true);
      toast(errorMessage(error, "读取会话失败"), { variant: "error" });
    } finally {
      if (request === chatsRequest.current) setLoading(false);
    }
  };

  const closeChat = () => {
    historyRequest.current++;
    setSelected(null);
    setHistory([]);
    setHistoryLoading(false);
    setHistoryError(false);
    setRecallStatus({});
  };

  useEffect(() => {
    closeChat();
    setChats([]);
    setSearch("");
    void loadChats("");
    return () => {
      chatsRequest.current++;
      historyRequest.current++;
    };
  }, [chatType, bot]);

  useEffect(() => {
    if (historyLoading || !shouldScrollToBottomRef.current || !historyViewportRef.current) return;
    const frame = window.requestAnimationFrame(() => {
      const viewport = historyViewportRef.current;
      if (viewport) viewport.scrollTop = viewport.scrollHeight;
      shouldScrollToBottomRef.current = false;
    });
    return () => window.cancelAnimationFrame(frame);
  }, [history, historyLoading]);

  const openChat = async (chat: ApiData) => {
    const request = ++historyRequest.current;
    const changesChat = String(selected?.chat_id || "") !== String(chat.chat_id || "") || String(selected?.bot_qq || "") !== String(chat.bot_qq || "");
    setSelected(chat);
    setHistoryLoading(true);
    setHistoryError(false);
    shouldScrollToBottomRef.current = true;
    setRecallStatus({});
    if (changesChat) setHistory([]);
    try {
      const data = await api<ApiData>("/api/message/history", {
        method: "POST",
        body: JSON.stringify({ bot_qq: bot || chat.bot_qq, chat_type: chatType, chat_id: chat.chat_id, count: 50 }),
      });
      if (request !== historyRequest.current) return;
      const messages = Array.isArray(data.data?.messages) ? data.data.messages : [];
      const mentionIds = [...new Set(messages.flatMap(messageMentionIds))];
      if (!mentionIds.length) {
        setHistory(messages);
        return;
      }
      try {
        const nicknameData = await api<ApiData>("/api/message/nicknames", {
          method: "POST",
          body: JSON.stringify({ user_ids: mentionIds, bot_qq: bot || chat.bot_qq }),
        });
        const fallbackNames = nicknameData.data?.nicknames && typeof nicknameData.data.nicknames === "object" ? nicknameData.data.nicknames : {};
        if (request === historyRequest.current) setHistory(messages.map((message: ApiData) => ({ ...message, mentions: { ...fallbackNames, ...mentionMap(message) } })));
      } catch {
        if (request === historyRequest.current) setHistory(messages);
      }
    } catch (error) {
      if (request !== historyRequest.current) return;
      setHistoryError(true);
      toast(errorMessage(error, "读取历史失败"), { variant: "error" });
    } finally {
      if (request === historyRequest.current) setHistoryLoading(false);
    }
  };

  const send = async () => {
    if (sending || !selected || (!draft.trim() && !image)) return;
    const conversation = historyRequest.current;
    const sentText = draft.trim();
    const sentImage = image;
    const sentQuotedMessage = quotedMessage;
    const form = new FormData();
    form.append("bot_qq", bot || String(selected.bot_qq || ""));
    form.append("chat_type", chatType);
    form.append("chat_id", String(selected.chat_id));
    form.append("msg_type", messageType);
    form.append("content", sentText);
    if (sentQuotedMessage?.message_id) form.append("reply_message_id", String(sentQuotedMessage.message_id));
    if (sentQuotedMessage?.message_seq) form.append("reply_message_seq", String(sentQuotedMessage.message_seq));
    if (sentImage) form.append("image", sentImage);
    setSending(true);
    try {
      const request = api("/api/message/send", { method: "POST", body: form }).then(
        () => ({ state: "success" as const }),
        (error: unknown) => ({ state: "error" as const, error }),
      );
      let timeoutId = 0;
      const result = await Promise.race([
        request,
        new Promise<{ state: "pending" }>((resolve) => { timeoutId = window.setTimeout(() => resolve({ state: "pending" }), 8000); }),
      ]);
      window.clearTimeout(timeoutId);
      const clearSentDraft = () => {
        setDrafts((all) => {
          const current = all[draftKey];
          if (!current) return all;
          return { ...all, [draftKey]: {
            ...current,
            text: current.text.trim() === sentText ? "" : current.text,
            image: current.image === sentImage ? null : current.image,
            quote: current.quote === sentQuotedMessage ? null : current.quote,
          } };
        });
      };
      if (result.state === "error") throw result.error;
      clearSentDraft();
      if (result.state === "success") {
        toast("消息发送成功");
        if (conversation === historyRequest.current) void openChat(selected);
      } else {
        toast("消息已提交，发送结果正在同步", { variant: "info" });
        void request.then((lateResult) => {
          if (lateResult.state === "success") {
            toast("消息发送成功");
            if (conversation === historyRequest.current) void openChat(selected);
          } else {
            toast(errorMessage(lateResult.error, "发送结果确认失败"), { variant: "error" });
          }
        });
      }
    } catch (error) { toast(errorMessage(error, "发送失败"), { variant: "error" }); }
    finally { setSending(false); }
  };

  const recall = async (message: ApiData) => {
    const messageId = message.message_id;
    if (!messageId || !await dialog.confirm({ title: "撤回消息", description: "确认撤回这条消息吗？", confirmLabel: "撤回", destructive: true })) return;
    const recallKey = String(messageId);
    setRecallStatus((current) => ({ ...current, [recallKey]: "撤回中…" }));
    try {
      await api("/api/message/recall", { method: "POST", body: JSON.stringify({ message_id: messageId, bot_qq: bot || selected?.bot_qq }) });
      setHistory((current) => current.map((item) => String(item.message_id || item.id) === recallKey ? { ...item, recalled: true } : item));
      setRecallStatus((current) => { const next = { ...current }; delete next[recallKey]; return next; });
      toast("消息已撤回");
    } catch (error) {
      setRecallStatus((current) => { const next = { ...current }; delete next[recallKey]; return next; });
      toast("撤回失败：" + errorMessage(error, "请求失败"), { variant: "error" });
    }
  };

  const editRemark = async () => {
    if (!selected) return;
    const remark = await dialog.prompt({ title: "群备注", description: "设置该群在面板中的备注名称，留空可清除备注。", defaultValue: String(selected.remark || selected.nickname || ""), confirmLabel: "保存", allowEmpty: true });
    if (remark === null) return;
    try {
      await api("/api/message/remarks", { method: "POST", body: JSON.stringify({ group_id: selected.chat_id, remark, qq: selected.group_qq || "" }) });
      toast("群备注已保存"); await loadChats();
    } catch (error) { toast(errorMessage(error, "备注保存失败"), { variant: "error" }); }
  };

  const selectedId = selected ? String(selected.chat_id || "") : "";
  const group = chatType === "group";
  const searchLabel = group ? "搜索群名称或群号" : "搜索好友昵称或 QQ";
  const resetSearch = () => { setSearch(""); void loadChats(""); };
  const refreshContacts = () => { onRefreshBots(); void loadChats(); };

  return <section className="messages-page">
    <div className="messages-workspace" data-chat-open={Boolean(selected)}>
      <Card className="messages-directory">
        <div className="messages-filters">
          <div className="flex items-center gap-2">
            <h2 className="text-[15px] font-semibold">会话列表</h2>
            <span className="messages-count">{loading ? "…" : chats.length}</span>
            <button type="button" className="messages-icon ml-auto" onClick={refreshContacts} disabled={loading || botsLoading} title="刷新机器人与联系人" aria-label="刷新机器人与联系人">
              <RefreshCw size={16} className={loading || botsLoading ? "animate-spin" : ""} />
            </button>
          </div>
          <div className="messages-tabs" role="group" aria-label="会话类型">
            <button type="button" aria-pressed={group} onClick={() => setChatType("group")}><UsersRound size={15} />群消息</button>
            <button type="button" aria-pressed={!group} onClick={() => setChatType("user")}><UserRound size={15} />好友消息</button>
          </div>
          <form className="messages-search" role="search" onSubmit={(event) => { event.preventDefault(); void loadChats(); }}>
            <button type="submit" className="messages-icon" aria-label="查询会话" title="查询会话"><Search size={16} /></button>
            <input aria-label={searchLabel} placeholder={searchLabel} value={search} enterKeyHint="search" onChange={(event) => {
              const value = event.target.value;
              setSearch(value);
              if (!value) void loadChats("");
            }} />
            {search && <button type="button" className="messages-icon" aria-label="清空搜索" onClick={resetSearch}><X size={15} /></button>}
          </form>
        </div>
        <div className="messages-chat-list" aria-busy={loading}>
          {loading ? <Busy /> : chatsError ? <div className="messages-empty">
            <p>会话列表加载失败</p>
            <Button variant="link" onClick={refreshContacts}>重新加载</Button>
          </div> : chats.length ? chats.map((chat, index) => {
            const active = selectedId === String(chat.chat_id || "") && String(selected?.bot_qq || "") === String(chat.bot_qq || "");
            const name = chatDisplayName(chat);
            const time = String(chat.last_time || "");
            return <button key={String(chat.bot_qq || "") + "-" + String(chat.chat_id || index)} type="button" onClick={() => openChat(chat)}
              className="messages-contact" aria-current={active ? "true" : undefined} title={name + " · " + chat.chat_id}>
              <LazyAvatar src={avatarUrl(chat)} label={name} className="messages-avatar size-10" />
              <span className="min-w-0 flex-1">
                <span className="flex items-baseline gap-1.5">
                  <strong className="min-w-0 flex-1 truncate text-sm font-semibold">{name}</strong>
                  <time className="text-[11px] tabular-nums text-muted-foreground" title={time}>{time.slice(11, 16)}</time>
                </span>
                <span className="mt-1 block truncate text-xs text-muted-foreground">{chat.last_content || "暂无消息"}</span>
                {!bot && bots.length > 1 && <span className="mt-1 block truncate text-[11px] text-muted-foreground">接入账号 {chat.bot_qq}</span>}
              </span>
            </button>;
          }) : <div className="messages-empty">
            {search ? <><Search size={24} /><p>没有找到匹配的会话</p><Button variant="link" onClick={resetSearch}>清空搜索</Button></> :
              <>{group ? <UsersRound size={24} /> : <UserRound size={24} />}<p>{group ? "暂无群聊" : "暂无好友"}</p></>}
          </div>}
        </div>
      </Card>
      <Card className="messages-conversation">
        {!selected ? <div className="messages-welcome">
          <div className="messages-illustration" aria-hidden="true"><MessagesSquare size={44} strokeWidth={1.7} /><Send size={24} /></div>
          <h2>选择一个会话</h2>
          <p>在左侧选择{group ? "群聊" : "好友"}，查看历史消息或发送新消息</p>
        </div> : <>
          <div className="messages-header">
            <button type="button" className="messages-icon messages-back" onClick={closeChat} aria-label="返回会话列表"><ArrowLeft size={19} /></button>
            <LazyAvatar src={avatarUrl(selected)} label={chatDisplayName(selected)} className="messages-avatar size-10" />
            <div className="min-w-0 flex-1">
              <h2 className="truncate text-[15px] font-semibold" title={chatDisplayName(selected)}>{chatDisplayName(selected)}</h2>
              <div className="messages-identity">
                <span>{group ? "群号 " : "QQ "}{selected.chat_id}</span><span>接入账号 {selected.bot_qq || bot || "自动选择"}</span>
              </div>
            </div>
            {group && <button type="button" className="messages-icon" onClick={editRemark} title="群备注" aria-label="群备注"><PencilLine size={16} /></button>}
            <button type="button" className="messages-icon" onClick={() => openChat(selected)} disabled={historyLoading} title="刷新消息" aria-label="刷新消息">
              <RefreshCw size={16} className={historyLoading ? "animate-spin" : ""} />
            </button>
          </div>
          <div ref={historyViewportRef} className="messages-history" aria-label="历史消息" aria-busy={historyLoading}>
            {history.length ? history.map((message, index) => {
              const id = message.message_id || message.id;
              const outgoing = Boolean(message.is_self);
              const senderId = outgoing ? String(message.bot_qq || selected.bot_qq || bot || "") : messageSenderId(message);
              const sender = outgoing ? "我" : String(message.nickname || senderId || "未知用户");
              const avatar = senderId ? "https://thirdqq.qlogo.cn/g?b=qq&nk=" + encodeURIComponent(senderId) + "&s=100" : "";
              const timestamp = String(message.timestamp || "");
              const date = timestamp.slice(0, 10);
              return <div key={String(id || index)}>
                {date && date !== String(history[index - 1]?.timestamp || "").slice(0, 10) && <div className="messages-date">{date}</div>}
                <div className="messages-row" data-outgoing={outgoing}>
                  <LazyAvatar src={avatar} label={sender} className="messages-avatar size-8" />
                  <div className="messages-body">
                    <div className="messages-meta">
                      <span className="truncate" title={sender}>{sender}</span>
                      {senderId && senderId !== sender && <span>QQ {senderId}</span>}
                      <time title={timestamp}>{timestamp.slice(11) || timestamp}</time>
                    </div>
                    <div className="messages-text">
                      <div className="messages-bubble" data-recalled={Boolean(message.recalled)}><MessageContent message={message} /></div>
                      <MessageActions message={message} recalling={Boolean(recallStatus[String(id)])}
                        onQuote={() => { updateDraft({ quote: message }); requestAnimationFrame(() => draftRef.current?.focus()); }}
                        onRecall={() => void recall(message)} onInspect={() => setRawMessage(message)} />
                    </div>
                  </div>
                </div>
              </div>;
            }) : historyLoading ? <Busy /> : historyError ? <div className="messages-empty">
              <p>历史消息加载失败</p><Button variant="link" onClick={() => openChat(selected)}>重新加载</Button>
            </div> : <div className="messages-empty"><MessageCircle size={26} /><p>暂无历史消息</p></div>}
          </div>
          <div className="messages-composer">
            {quotedMessage && <div className="messages-attachment">
              <Reply size={16} />
              <div className="min-w-0 flex-1">
                <p className="truncate font-medium">引用 {quotedMessage.is_self ? "我" : String(quotedMessage.nickname || messageSenderId(quotedMessage) || "该成员")}</p>
                <p className="truncate text-muted-foreground">{quotedMessageSummary(quotedMessage)}</p>
              </div>
              <button type="button" className="messages-icon" title="取消引用" aria-label="取消引用" onClick={() => updateDraft({ quote: null })}><X size={16} /></button>
            </div>}
            {image && <div className="messages-attachment">
              <FileImage size={16} /><span className="min-w-0 flex-1 truncate">{image.name}</span>
              <button type="button" className="messages-icon" title="移除图片" aria-label="移除图片" onClick={() => updateDraft({ image: null })}><X size={16} /></button>
            </div>}
            <textarea ref={draftRef} aria-label="消息内容" value={draft} onChange={(event) => updateDraft({ text: event.target.value })}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                  event.preventDefault();
                  void send();
                }
              }} placeholder={messageType === "media" ? "输入图片、视频、语音或文件 URL" : "输入消息内容…"} />
            <div className="messages-tools">
              <select aria-label="消息类型" value={messageType} onChange={(event) => updateDraft({ type: event.target.value as ConversationDraft["type"] })}>
                <option value="text">普通消息</option><option value="media">资源链接</option>
              </select>
              <input ref={imageInputRef} hidden type="file" accept="image/*" onChange={(event) => {
                const file = event.target.files?.[0];
                if (file) updateDraft({ image: file });
                event.target.value = "";
              }} />
              <button type="button" className="messages-icon" title="选择图片" aria-label="选择图片" onClick={() => imageInputRef.current?.click()}><FileImage size={18} /></button>
              <span className="messages-keyboard">Enter 发送，Shift + Enter 换行</span>
              <Button onClick={send} disabled={sending || (!draft.trim() && !image)}><Send className="size-4" />{sending ? "发送中" : "发送"}</Button>
            </div>
          </div>
        </>}
      </Card>
    </div>
    <Dialog open={Boolean(rawMessage)} onOpenChange={(open) => { if (!open) setRawMessage(null); }}>
      <DialogContent>
        <DialogTitle>原始消息内容</DialogTitle>
        <DialogDescription>查看该消息未经显示层格式化的 OneBot 事件、消息原文和 PB 数据。</DialogDescription>
        {rawMessage && (() => {
          const pb = rawPbInfo(rawMessage);
          return <div className="space-y-3">
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground"><span>消息 ID：{String(rawMessage.message_id || rawMessage.id || "未知")}</span><span>时间：{String(rawMessage.timestamp || "未知")}</span></div>
          <div><p className="mb-1 text-xs font-medium text-muted-foreground">OneBot 原始事件</p><pre className="max-h-[36dvh] max-w-full overflow-auto rounded-md bg-muted p-3 text-xs leading-5">{rawMessageText(rawMessage)}</pre></div>
          {rawMessage.raw_content && <div><p className="mb-1 text-xs font-medium text-muted-foreground">原始消息文本</p><pre className="max-h-40 max-w-full overflow-auto rounded-md bg-muted p-3 text-xs leading-5">{String(rawMessage.raw_content)}</pre></div>}
          <div>
            <div className="mb-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs font-medium text-muted-foreground">
              <span>PB 原始数据</span>
              {pb && <><span>{String(pb.encoding || "hex").toUpperCase()}</span><span>{Number(pb.byte_length || 0).toLocaleString()} 字节</span>{pb.command && <span className="min-w-0 break-all font-normal">{String(pb.command)}</span>}</>}
            </div>
            {pb ? <pre className="max-h-[32dvh] max-w-full overflow-auto whitespace-pre-wrap break-all rounded-md bg-slate-950 p-3 font-mono text-xs leading-5 text-slate-200">{rawPbText(pb) || "PB 数据为空"}</pre> : <p className="rounded-md border border-dashed bg-muted/40 px-3 py-2 text-xs text-muted-foreground">该消息来源未提供 PB 原始数据。已连接的 QQ 新消息会在这里显示 PB；OneBot 接入是否提供取决于上游实现。</p>}
          </div>
        </div>;
        })()}
      </DialogContent>
    </Dialog>
  </section>;
}

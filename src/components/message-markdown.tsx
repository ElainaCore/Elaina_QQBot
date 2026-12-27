import { Fragment, memo, useState, type ReactNode } from "react";
import { Marked, type MarkedToken, type Token } from "marked";
import "@/styles/message-markdown.css";

// A standalone QQ tag must not start an HTML block that swallows the following lines.
// Only use the lexer. Render its tokens directly as React nodes, never as HTML.
const lexer = new Marked({ gfm: true, breaks: true, tokenizer: { html: () => undefined } });

export function isMarkdownText(text: string): boolean {
  if (/^ {0,3}(?:#{1,6}[ \t]+\S|>[ \t]+\S|```|~~~|[-*+] \[[ xX]\] |\|? *:?-{3,}:? *\|)/m.test(text)) return true;
  if (/\*\*[^*\r\n]+\*\*|__[^_\r\n]+__|~~[^~\r\n]+~~|`[^`\r\n]+`|\[[^\[\]\r\n]*\]\([^\s)]+\)/.test(text)) return true;
  if (/(?:^|\s)\*[^*\s][^*\r\n]*\*(?:$|\s|[，。！？])/.test(text)) return true;
  if (/<qqbot-(?:at-user|at-everyone|cmd-input)\b/i.test(text)) return true;
  // A single number, "#帮助" or a lone dash can be a bot command.
  return (text.match(/^ {0,3}(?:[-+*]|\d{1,9}\.)[ \t]+\S/gm)?.length || 0) >= 2;
}

type Mentions = Record<string, string>;
function mentionName(id: string, names: Mentions) {
  return id === "all" ? "全体成员" : Object.hasOwn(names, id) ? String(names[id]) : id;
}

export function renderMentionText(text: string, names: Mentions): ReactNode {
  const nodes: ReactNode[] = [];
  let cursor = 0;
  for (const match of text.matchAll(/<@!?([\w-]+)>|@(\d{4,12}(?!\d)|all\b)/g)) {
    if (match.index > cursor) nodes.push(text.slice(cursor, match.index));
    const id = match[1] || match[2];
    nodes.push(<span className="qq-mention" key={match.index}>@{mentionName(id, names)}</span>);
    cursor = match.index + match[0].length;
  }
  if (!nodes.length) return text;
  if (cursor < text.length) nodes.push(text.slice(cursor));
  return nodes;
}

function renderQQTag(raw: string, mentions: Mentions): ReactNode {
  const type = /^<qqbot-(at-user|at-everyone|cmd-input)\b/i.exec(raw)?.[1]?.toLowerCase();
  if (!type) return raw;
  const fields = new Map<string, string>();
  for (const match of raw.matchAll(/\s(id|text|show)\s*=\s*(?:"([^"]*)"|'([^']*)')/gi)) {
    fields.set(match[1].toLowerCase(), match[2] ?? match[3]);
  }
  if (type === "cmd-input") {
    const label = fields.get("show") || fields.get("text");
    return label ? <span className="qq-command">{label}</span> : raw;
  }
  const id = type === "at-everyone" ? "all" : fields.get("id");
  return id ? <span className="qq-mention">@{mentionName(id, mentions)}</span> : raw;
}

function httpUrl(value: string): string | undefined {
  if (!/^https?:\/\//i.test(value)) return;
  try {
    const url = new URL(value.replaceAll("&amp;", "&"));
    if (!url.username && !url.password && (url.protocol === "https:" || url.protocol === "http:")) return url.href;
  } catch { /* Keep the label if the destination is malformed. */ }
}

function MarkdownImage({ href, text }: { href: string; text: string }) {
  const [failed, setFailed] = useState(false);
  const src = httpUrl(href);
  const size = /\s*#(\d{1,5})px\s*#(\d{1,5})px\s*$/i.exec(text);
  const alt = (size ? text.slice(0, size.index) : text).trim() || "图片";
  if (!src || failed) return <span className="qq-image-alt">[{alt}]</span>;
  return <img src={src} alt={alt} width={Number(size?.[1]) || undefined} height={Number(size?.[2]) || undefined}
    referrerPolicy="no-referrer" loading="lazy" decoding="async" onError={() => setFailed(true)} />;
}

function renderTokens(tokens: Token[], mentions: Mentions): ReactNode {
  const render = (children: Token[]) => renderTokens(children, mentions);
  const renderToken = (token: MarkedToken): ReactNode => {
    switch (token.type) {
      case "space": case "def": return null;
      case "br": return <br />;
      case "hr": return <hr />;
      case "html": return renderQQTag(token.raw, mentions);
      case "escape": return token.text;
      case "text": return token.tokens ? render(token.tokens) : renderMentionText(token.text, mentions);
      case "paragraph": return <p>{render(token.tokens)}</p>;
      case "strong": return <strong>{render(token.tokens)}</strong>;
      case "em": return <em>{render(token.tokens)}</em>;
      case "del": return <del>{render(token.tokens)}</del>;
      case "heading": {
        const Heading = (["h1", "h2", "h3", "h4", "h5", "h6"] as const)[token.depth - 1];
        return <Heading>{render(token.tokens)}</Heading>;
      }
      case "code": return <pre><code>{token.text}</code></pre>;
      case "codespan": return <code>{token.text}</code>;
      case "blockquote": return <blockquote>{render(token.tokens)}</blockquote>;
      case "list": return token.ordered ? <ol start={typeof token.start === "number" ? token.start : 1}>{render(token.items)}</ol> : <ul>{render(token.items)}</ul>;
      case "list_item": return <li>{render(token.tokens)}</li>;
      case "checkbox": return <input type="checkbox" disabled checked={token.checked} />;
      case "link": {
        const href = httpUrl(token.href);
        return href ? <a href={href} target="_blank" rel="noopener noreferrer" title={token.title || undefined}>{render(token.tokens)}</a> : render(token.tokens);
      }
      case "image": return <MarkdownImage key={token.href} href={token.href} text={token.text} />;
      case "table": return <div className="qq-table">
        <table>
          <thead><tr>{token.header.map((cell, i) => <th key={i} style={{ textAlign: cell.align || "left" }}>{render(cell.tokens)}</th>)}</tr></thead>
          <tbody>{token.rows.map((row, i) => <tr key={i}>
            {row.map((cell, j) => <td key={j} style={{ textAlign: cell.align || "left" }}>{render(cell.tokens)}</td>)}
          </tr>)}</tbody>
        </table>
      </div>;
    }
  };
  return tokens.map((token, index) => <Fragment key={index}>{renderToken(token as MarkedToken)}</Fragment>);
}

export const MessageMarkdown = memo(function MessageMarkdown({ content, mentions = {} }: {
  content: string;
  mentions?: Mentions;
}) {
  try {
    const tokens = lexer.lexer(content);
    if (tokens.length === 1 && tokens[0].type === "paragraph") {
      return <span className="message-markdown">{renderTokens(tokens[0].tokens || [], mentions)}</span>;
    }
    return <div className="message-markdown">{renderTokens(tokens, mentions)}</div>;
  } catch {
    return <span className="whitespace-pre-wrap">{content}</span>;
  }
});

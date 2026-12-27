import { useEffect, useMemo, useState } from "react";
import {
  AlertCircle, ArrowDown, ArrowUp, ArrowUpDown, CheckCircle2, ChevronLeft,
  ChevronRight, Columns3, Database, Download, KeyRound, Loader2, Play,
  RefreshCw, Search, Table2, TerminalSquare, Trash2, X,
} from "lucide-react";
import { api, type ApiData } from "@/api";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useAppDialog } from "@/components/ui/app-dialog";
import { useToast } from "@/components/ui/toast";
import { Busy, errorMessage } from "@/features/shared";
import "@/styles/database.css";

type Column = { name: string; type: string; pk?: boolean; notnull?: boolean };
type Table = { name: string; count: number; columns: Column[] };
type FileInfo = { name: string; label: string; path: string; size: number };
type Result = { data?: ApiData[]; columns?: Column[]; total?: number; truncated?: boolean; message?: string; affected?: number };
type Sort = { name: string; dir: "ASC" | "DESC" };

const labels: Record<string, string> = {
  timestamp: "时间", content: "内容", source: "来源", level: "级别", user_id: "QQ",
  group_id: "群号", message_id: "消息 ID", message_type: "类型", raw_data: "原始数据",
  extra: "附加数据", id: "ID",
};

function compactColumns(columns: Column[], file: string) {
  const defaults = ["timestamp", "content", "source"];
  if (/framework/i.test(file)) defaults.push("level");
  if (/message|lifecycle/i.test(file)) defaults.push("user_id", "group_id", "message_type");
  const compact = /framework|error|message|lifecycle/i.test(file)
    ? columns.filter(({ name }) => defaults.includes(name))
    : columns.filter(({ name }) => !["id", "raw_data", "extra", "level"].includes(name));
  return compact.length ? compact : columns;
}

function exportCsv(filename: string, columns: Column[], rows: ApiData[]) {
  const quote = (value: unknown) => '"' + String(value ?? "").replaceAll('"', '""') + '"';
  const csv = [
    columns.map(({ name }) => quote(name)).join(","),
    ...rows.map((row) => columns.map(({ name }) => quote(row[name])).join(",")),
  ].join("\r\n");
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob(["\uFEFF", csv], { type: "text/csv;charset=utf-8" }));
  link.download = filename + ".csv";
  link.click();
  URL.revokeObjectURL(link.href);
}

// Keep table data tied to the exact request that produced it, even during fast navigation.
function useDatabaseRead<T>(endpoint: string, params?: ApiData, version = 0) {
  const body = JSON.stringify(params);
  const [revision, setRevision] = useState(0);
  const [state, setState] = useState<{ body?: string; data?: T; error?: string; busy: boolean }>({ busy: true });
  useEffect(() => {
    const controller = new AbortController();
    setState((previous) => ({ body, busy: true, data: previous.body === body ? previous.data : undefined }));
    api<T>("/api/database/" + endpoint, { method: body ? "POST" : "GET", body, signal: controller.signal })
      .then((data) => {
        if (!controller.signal.aborted) setState({ body, data, busy: false });
      })
      .catch((error) => {
        if (!controller.signal.aborted) setState({ body, error: errorMessage(error, "读取失败"), busy: false });
      });
    return () => controller.abort();
  }, [body, endpoint, revision, version]);
  const current = state.body === body ? state : { busy: true };
  return { ...current, refresh: () => setRevision((value) => value + 1) };
}

function SearchBox({ value, onChange, label }: { value: string; onChange: (value: string) => void; label: string }) {
  return (
    <div className="db-search">
      <Search aria-hidden />
      <Input value={value} aria-label={label} placeholder={label} onChange={(event) => onChange(event.target.value)} />
      {value && <button aria-label="清空搜索" onClick={() => onChange("")}><X /></button>}
    </div>
  );
}

function Placeholder({ message, retry, failed = !!retry }: { message: string; retry?: () => void; failed?: boolean }) {
  return (
    <div className="db-placeholder" role={failed ? "alert" : "status"}>
      {failed ? <AlertCircle className="text-destructive" /> : <Table2 />}
      <p>{message}</p>
      {retry && <Button size="sm" variant="outline" onClick={retry}><RefreshCw />{failed ? "重试" : "刷新"}</Button>}
    </div>
  );
}

function fileSize(file: FileInfo) {
  const size = Number(file.size) || 0;
  return size >= 1048576 ? (size / 1048576).toFixed(1) + " MB" : Math.ceil(size / 1024) + " KB";
}

export function DatabasePage() {
  const files = useDatabaseRead<{ databases: FileInfo[] }>("list");
  const [chosen, setChosen] = useState("");
  const databases = files.data?.databases ?? [];
  const file = databases.find(({ path }) => path === chosen) ?? databases[0];
  return (
    <section className="db-page">
      {!file ? (
        <Card className="flex flex-1 flex-col justify-center">
          {files.busy ? <Busy /> : (
            <Placeholder message={files.error || "暂无可用的数据库文件"} retry={files.refresh} failed={!!files.error} />
          )}
        </Card>
      ) : (
        <Browser databases={databases} file={file} choose={setChosen} refresh={files.refresh} />
      )}
    </section>
  );
}

const modes = [
  ["data", "数据", Table2],
  ["schema", "表结构", Columns3],
  ["sql", "SQL 查询", TerminalSquare],
] as const;

function Browser({ databases, file, choose, refresh }: {
  databases: FileInfo[]; file: FileInfo; choose: (path: string) => void; refresh: () => void;
}) {
  const [active, setActive] = useState("");
  const [filter, setFilter] = useState("");
  const [fileFilter, setFileFilter] = useState("");
  const [mode, setMode] = useState<(typeof modes)[number][0]>("data");
  const [writing, setWriting] = useState(false);
  const [version, setVersion] = useState(0);
  const tablesRead = useDatabaseRead<{ tables: Table[] }>("tables", { path: file.path });
  const matchingFiles = useMemo(() => {
    const term = fileFilter.trim().toLowerCase();
    return term ? databases.filter((db) =>
      [db.name, db.label, db.path].some((field) => field?.toLowerCase().includes(term)),
    ) : databases;
  }, [databases, fileFilter]);
  const tables = tablesRead.data?.tables ?? [];
  const table = tables.find(({ name }) => name === active) ?? tables[0];
  const matching = tables.filter((item) => item.name.toLowerCase().includes(filter.trim().toLowerCase()));
  const selectTable = (name: string) => {
    setActive(name);
    setMode("data");
  };
  const selectFile = (path: string) => {
    if (path === file.path) return;
    setFilter("");
    selectTable("");
    choose(path);
  };
  const reloadTables = () => {
    tablesRead.refresh();
    setVersion((value) => value + 1);
  };

  return (
    <div className="db-browser">
      <Card className="db-nav">
        <div className="db-nav-top">
          <h2><Database />数据库文件 <small>{databases.length}</small></h2>
          <label className="db-file-picker">
            <Database />
            <select aria-label="数据库文件" value={file.path} disabled={writing}
              onChange={(event) => selectFile(event.target.value)} title={file.path}>
              {databases.map((db) => (
                <option key={db.path} value={db.path}>
                  {db.name} · {db.label} · {fileSize(db)}
                </option>
              ))}
            </select>
          </label>
          <Button size="icon-sm" variant="ghost" title="刷新数据库" aria-label="刷新数据库" disabled={writing || tablesRead.busy}
            onClick={() => { refresh(); reloadTables(); }}>
            <RefreshCw className={tablesRead.busy ? "animate-spin" : ""} />
          </Button>
        </div>
        <SearchBox value={fileFilter} onChange={setFileFilter} label="搜索文件或账号" />
        <nav aria-label="数据库文件列表" className="db-file-list">
          {matchingFiles.map((db) => (
            <button key={db.path} disabled={writing} title={db.path}
              aria-current={file.path === db.path ? "true" : undefined} onClick={() => selectFile(db.path)}>
              <span className="truncate">{db.name}</span>
              <small>
                <span className="truncate">{db.label || db.path}</span>
                <span>{fileSize(db)}</span>
              </small>
            </button>
          ))}
          {!matchingFiles.length && <p>没有匹配的文件</p>}
        </nav>
        <div className="db-table-tools">
          <h2><Table2 />数据表 <small>{tables.length}</small></h2>
          <SearchBox value={filter} onChange={setFilter} label="搜索数据表" />
        </div>
        <nav aria-label="数据表" className="db-table-list">
          {matching.map((item) => (
            <button key={item.name} title={item.name} disabled={writing}
              aria-current={table?.name === item.name ? "true" : undefined} onClick={() => selectTable(item.name)}>
              <Table2 /><span className="truncate">{item.name}</span>
              <small>{Number(item.count || 0).toLocaleString()}</small>
            </button>
          ))}
          {!matching.length && <p>
            {tablesRead.busy ? "正在读取…" : tablesRead.error ? "读取失败" : filter ? "没有匹配的数据表" : "暂无数据表"}
          </p>}
        </nav>
      </Card>

      <Card className="db-view">
        <div className="db-tabs" role="group" aria-label="浏览模式">
          {modes.map(([id, title, Icon]) => (
            <button key={id} aria-pressed={id === mode} disabled={writing}
              onClick={() => setMode(id)}>
              <Icon />{title}
            </button>
          ))}
          <span title={file.path}>{file.name}</span>
        </div>
        <div className="db-pane" hidden={mode !== "sql"}>
          <SqlPanel key={file.path} file={file} setWriting={setWriting} onWrite={reloadTables} />
        </div>
        <div className="db-pane" hidden={mode === "sql"}>
          {table ? (
            <TablePanel key={file.path + "/" + table.name} file={file} table={table} version={version}
              refreshTables={tablesRead.refresh} setWriting={setWriting} schema={mode === "schema"} />
          ) : tablesRead.busy ? <Busy /> : (
            <Placeholder message={tablesRead.error || "此数据库还没有数据表"} retry={tablesRead.error ? tablesRead.refresh : undefined} />
          )}
        </div>
      </Card>
    </div>
  );
}

function Pager({ page, total, size, onPage, onSize, disabled }: {
  page: number; total: number; size: number; onPage: (page: number) => void;
  onSize?: (size: number) => void; disabled?: boolean;
}) {
  const count = Math.max(1, Math.ceil(total / size));
  return (
    <footer className="db-pager">
      <span>共 {total.toLocaleString()} 行</span>
      {onSize && (
        <select aria-label="每页记录数" disabled={disabled} value={size} onChange={(event) => onSize(Number(event.target.value))}>
          {[25, 50, 100, 200].map((value) => <option key={value} value={value}>{value} 行 / 页</option>)}
        </select>
      )}
      <div>
        <Button size="icon-sm" variant="outline" aria-label="上一页" disabled={disabled || page <= 1}
          onClick={() => onPage(page - 1)}><ChevronLeft /></Button>
        <input aria-label="跳转页码" key={page} defaultValue={page} type="number" min={1} max={count}
          disabled={disabled || count === 1}
          onKeyDown={(event) => { if (event.key === "Enter") event.currentTarget.blur(); }}
          onBlur={(event) => {
            const value = event.currentTarget.valueAsNumber;
            const target = Number.isInteger(value) ? Math.min(count, Math.max(1, value)) : page;
            event.currentTarget.value = String(target);
            if (target !== page) onPage(target);
          }} />
        <span>/ {count}</span>
        <Button size="icon-sm" variant="outline" aria-label="下一页" disabled={disabled || page >= count}
          onClick={() => onPage(page + 1)}><ChevronRight /></Button>
      </div>
    </footer>
  );
}

function RecordGrid({ columns, rows, offset, selected, select, sort, order, label }: {
  columns: Column[]; rows: ApiData[]; offset: number; selected?: number[]; select?: (ids: number[]) => void;
  sort?: Sort; order?: (value?: Sort) => void; label: string;
}) {
  const [cell, setCell] = useState<{ name: string; text: string } | null>(null);
  const ids = select ? rows.map((row) => row._rowid).filter(Number.isSafeInteger) : [];
  const selectedIds = new Set(selected);
  const selectedCount = ids.filter((id) => selectedIds.has(id)).length;
  return <>
    <div className="db-grid" tabIndex={0} role="region" aria-label={label}>
      <table>
        <thead>
          <tr>
            <th className="db-check">
              {select ? (
                <input type="checkbox" aria-label="选择当前显示的记录" disabled={!ids.length}
                  ref={(node) => { if (node) node.indeterminate = selectedCount > 0 && selectedCount < ids.length; }}
                  checked={ids.length > 0 && selectedCount === ids.length}
                  onChange={(event) => select(event.target.checked ? ids : [])} />
              ) : "#"}
            </th>
            {columns.map(({ name, type }, index) => {
              const direction = sort?.name === name ? sort.dir : undefined;
              const Icon = direction === "ASC" ? ArrowUp : direction === "DESC" ? ArrowDown : ArrowUpDown;
              const title = order && Object.hasOwn(labels, name) ? labels[name] : name;
              return (
                <th key={index} scope="col" title={[name, type].filter(Boolean).join(" · ")}
                  aria-sort={direction === "ASC" ? "ascending" : direction === "DESC" ? "descending" : undefined}>
                  {order && /^[\p{L}\p{N}_]+$/u.test(name) ? (
                    <button onClick={() => order(direction === "DESC" ? undefined : { name, dir: direction ? "DESC" : "ASC" })}>
                      {title}<Icon />
                    </button>
                  ) : title}
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, index) => (
            <tr key={index} data-selected={selectedIds.has(row._rowid)}>
              <td className="db-check">
                {select ? (
                  <input type="checkbox" aria-label={"选择第 " + (offset + index + 1) + " 行"}
                    disabled={!Number.isSafeInteger(row._rowid)} checked={selectedIds.has(row._rowid)}
                    onChange={(event) => select(event.target.checked
                      ? [...selectedIds, row._rowid]
                      : [...selectedIds].filter((id) => id !== row._rowid))} />
                ) : offset + index + 1}
              </td>
              {columns.map(({ name }, columnIndex) => {
                const value = row[name];
                const text = String(value ?? "");
                return (
                  <td key={columnIndex} data-field={name}>
                    {value == null ? <i>NULL</i> : name === "level" && /^[A-Za-z]{2,10}$/.test(text) ? (
                      <span className="db-level" data-level={text.toUpperCase()}>{text}</span>
                    ) : text.length > 18 || /[\n\r]/.test(text) ? (
                      <button title="查看完整内容" onClick={() => setCell({ name, text })}>{text.slice(0, 240)}</button>
                    ) : text}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
      {!rows.length && <Placeholder message="暂无记录" />}
    </div>
    <Dialog open={Boolean(cell)} onOpenChange={(open) => { if (!open) setCell(null); }}>
      <DialogContent>
        <DialogTitle>{cell?.name}</DialogTitle>
        <DialogDescription className="sr-only">完整字段内容</DialogDescription>
        <pre className="max-h-[62dvh] min-w-0 overflow-auto whitespace-pre-wrap rounded-lg bg-muted p-4 text-xs">{cell?.text}</pre>
      </DialogContent>
    </Dialog>
  </>;
}

function TablePanel({ file, table, schema, version, refreshTables, setWriting }: {
  file: FileInfo; table: Table; schema: boolean; version: number;
  refreshTables: () => void; setWriting: (value: boolean) => void;
}) {
  const dialog = useAppDialog();
  const toast = useToast();
  const [page, setPage] = useState(1);
  const [size, setSize] = useState(50);
  const [search, setSearch] = useState("");
  const [sort, setSort] = useState<Sort>();
  const [technical, setTechnical] = useState(false);
  const [selected, setSelected] = useState<number[]>([]);
  const [deleting, setDeleting] = useState(false);
  const query = useDatabaseRead<Result>("query", {
    path: file.path, table: table.name, page, page_size: size, order_by: sort?.name, order_dir: sort?.dir,
  }, version);
  const total = query.data?.total ?? table.count ?? 0;
  const columns = query.data?.columns ?? table.columns ?? [];
  const compact = useMemo(() => compactColumns(columns, file.name), [columns, file.name]);
  const visible = technical ? columns : compact;
  const matches = useMemo(() => {
    const term = search.trim().toLowerCase();
    const rows = query.data?.data ?? [];
    return term ? rows.filter((row) =>
      visible.some(({ name }) => String(row[name] ?? "").toLowerCase().includes(term)),
    ) : rows;
  }, [query.data, visible, search]);

  useEffect(() => {
    setSelected([]);
    if (query.data) setPage((value) => Math.min(value, Math.max(1, Math.ceil(total / size))));
  }, [query.data, total, size]);

  const remove = async () => {
    if (deleting || !selected.length || !await dialog.confirm({
      title: "删除数据库记录",
      description: "删除「" + table.name + "」中选中的 " + selected.length + " 行？此操作不可撤销。",
      confirmLabel: "删除", destructive: true,
    })) return;
    setDeleting(true);
    setWriting(true);
    try {
      const data = await api<{ deleted: number }>("/api/database/delete", {
        method: "POST", body: JSON.stringify({ path: file.path, table: table.name, rowids: selected }),
      });
      toast("已删除 " + data.deleted + " 行");
      setSelected([]);
      refreshTables();
      const last = Math.max(1, Math.ceil((total - data.deleted) / size));
      if (page > last) setPage(last);
      else query.refresh();
    } catch (error) {
      toast(errorMessage(error, "删除失败"), { variant: "error" });
    } finally {
      setDeleting(false);
      setWriting(false);
    }
  };

  if (schema) return <>
    <div className="db-toolbar"><strong>{table.name}</strong><span>{table.columns?.length || columns.length} 个字段</span></div>
    <div className="db-grid">
      <table>
        <thead><tr><th>字段名</th><th>类型</th><th>主键</th><th>非空约束</th></tr></thead>
        <tbody>
          {(table.columns || columns).map((column) => (
            <tr key={column.name}>
              <td>{column.name}</td><td>{column.type || "—"}</td>
              <td>{column.pk ? <KeyRound className="size-4 text-primary" aria-label="主键" /> : "—"}</td>
              <td>{column.notnull ? "是" : "否"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  </>;

  return <>
    <div className="db-toolbar">
      <strong title={table.name}>{table.name}</strong>
      <SearchBox value={search} label="筛选本页记录" onChange={(value) => { setSelected([]); setSearch(value); }} />
      <div className="db-commands">
        {compact.length < columns.length && (
          <Button size="sm" variant="outline" aria-pressed={technical} onClick={() => {
            setSelected([]);
            if (technical && sort && !compact.some(({ name }) => name === sort.name)) setSort(undefined);
            setTechnical(!technical);
          }}>
            <Columns3 />{technical ? "精简字段" : "全部字段"}
          </Button>
        )}
        <Button size="sm" variant="outline" disabled={!matches.length || query.busy} title="导出本页可见记录"
          onClick={() => exportCsv(table.name + "-page-" + page, visible, matches)}>
          <Download />导出 CSV
        </Button>
        <Button size="sm" variant="outline" disabled={!selected.length || query.busy || deleting}
          className="text-destructive" onClick={remove}>
          <Trash2 />删除{selected.length ? " (" + selected.length + ")" : ""}
        </Button>
      </div>
    </div>
    {query.error ? <Placeholder message={query.error} retry={query.refresh} />
      : query.busy ? <Busy />
      : <RecordGrid columns={visible} rows={matches} offset={(page - 1) * size} label={table.name}
          selected={selected} select={setSelected} sort={sort}
          order={(next) => { setPage(1); setSort(next); }} />}
    <Pager page={page} total={total} size={size} disabled={query.busy || deleting}
      onPage={setPage} onSize={(value) => { setSize(value); setPage(1); }} />
  </>;
}

function SqlPanel({ file, setWriting, onWrite }: {
  file: FileInfo; setWriting: (value: boolean) => void; onWrite: () => void;
}) {
  const [sql, setSql] = useState("SELECT * FROM sqlite_master");
  const [result, setResult] = useState<Result | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [page, setPage] = useState(1);
  const rows = result?.data ?? [];
  const columns = (result?.columns ?? []).map((column) =>
    typeof column === "string" ? { name: column, type: "" } : column,
  );
  const size = 50;
  const offset = (page - 1) * size;

  const execute = async () => {
    if (busy || !sql.trim()) return;
    setBusy(true);
    setWriting(true);
    setResult(null);
    setError("");
    setPage(1);
    try {
      const data = await api<Result>("/api/database/sql", {
        method: "POST", body: JSON.stringify({ path: file.path, sql }),
      });
      setResult(data);
      if (data.affected != null) onWrite();
    } catch (error) {
      setError(errorMessage(error, "SQL 执行失败"));
    } finally {
      setBusy(false);
      setWriting(false);
    }
  };

  return <>
    <div className="db-sql">
      <textarea spellCheck={false} aria-label="SQL 语句" value={sql} rows={4} disabled={busy}
        onChange={(event) => setSql(event.target.value)}
        onKeyDown={(event) => {
          if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
            event.preventDefault();
            void execute();
          }
        }} />
      <div className="db-commands">
        <Button size="sm" onClick={execute} disabled={!sql.trim() || busy}>
          {busy ? <Loader2 className="animate-spin" /> : <Play />}执行
        </Button>
        <span>Ctrl + Enter</span>
        {rows.length > 0 && (
          <Button size="sm" variant="outline" onClick={() => exportCsv(file.name + "-sql", columns, rows)}>
            <Download />导出 CSV
          </Button>
        )}
      </div>
    </div>
    {error && <p className="db-result text-destructive" role="alert"><AlertCircle />{error}</p>}
    {result?.message && <p className="db-result" role="status"><CheckCircle2 className="text-success" />{result.message}</p>}
    {result?.truncated && <p className="db-result" role="status">结果较多，仅返回前 {rows.length} 行。</p>}
    {result?.data && <>
      <RecordGrid key={page} columns={columns} rows={rows.slice(offset, offset + size)} offset={offset} label="SQL 查询结果" />
      <Pager page={page} total={rows.length} size={size} onPage={setPage} />
    </>}
    {!error && !busy && !result && <Placeholder message="执行 SQL 后在此查看结果" />}
  </>;
}

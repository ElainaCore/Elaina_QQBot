import { useCallback, useEffect, useRef, useState } from "react";
import {
  ArrowRight, Check, CheckCircle2, CircleAlert, Clock3, CloudDownload,
  FileArchive, Gauge, Github, History, Loader2, Package, RefreshCw, Upload, X,
} from "lucide-react";
import { api } from "@/api";
import { useAppDialog } from "@/components/ui/app-dialog";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { useToast } from "@/components/ui/toast";
import { Busy, errorMessage } from "@/features/shared";
import "@/styles/update.css";

type Version = { version?: string; tag?: string; commit?: string; update_time?: string };
type CheckResult = { current_version?: string; latest_version?: string; has_update?: boolean; error?: string };
type Commit = { sha: string; full_sha: string; author: string; date: string; message: string };
type RouteResult = { mirror: string; success: boolean; latency: number; error?: string };
type Routes = { mirrors: string[]; custom_mirror: string; github_direct_mirror: string; fast_mirrors: RouteResult[] };
type Progress = { stage: string; message: string; progress: number; is_updating: boolean };
const labels: Record<string, string> = {
  checking: "检查中", preparing: "准备中", downloading: "下载中", backing_up: "备份中",
  updating: "更新中", completed: "更新完成", failed: "更新失败",
};

function VersionValue({ value }: { value?: string }) {
  if (!value || value === "unknown") return <strong>—</strong>;
  return <strong title={value}>{/^[a-f0-9]{40}$/i.test(value) ? value.slice(0, 8) : value}</strong>;
}

// 版本、更新检查和日志来自不同接口，网络异常时仍可查看本地信息和上传更新包。
function useUpdateData<T>(endpoint: string) {
  const [data, setData] = useState<T>();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const refresh = useCallback(() => setRevision(value => value + 1), []);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setLoading(true);
    setError("");
    api<{ data: T }>("/api/update/" + endpoint, { signal })
      .then(result => { if (!signal.aborted) setData(result.data); })
      .catch(err => { if (!signal.aborted) setError(errorMessage(err, "请求失败")); })
      .finally(() => { if (!signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [endpoint, revision]);
  return { data, error, loading, refresh };
}

function useProgress(job: number, onComplete: () => void) {
  const [progress, setProgress] = useState<Progress>();
  const [observedJob, setObservedJob] = useState(0);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let timer: number;
    let previous = job ? "preparing" : "";
    async function poll() {
      try {
        const { data } = await api<{ data: Progress }>("/api/update/progress", { signal });
        if (signal.aborted) return;
        setProgress(data);
        setObservedJob(job);
        setError("");
        if (previous && previous !== "completed" && data?.stage === "completed") onComplete();
        previous = data?.stage;
      } catch (err) {
        if (!signal.aborted) setError(errorMessage(err, "暂时无法读取更新进度"));
      } finally {
        if (!signal.aborted) timer = window.setTimeout(poll, 2500);
      }
    }
    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [job, onComplete]);
  return { progress: observedJob === job ? progress : undefined, error, awaitingProgress: observedJob !== job };
}

function ProgressCard({ progress }: { progress: Progress }) {
  const { stage, message } = progress;
  if (stage === "idle" || !stage) return null;
  const percent = Math.max(0, Math.min(100, Number(progress.progress) || 0));
  return <Card className="release-progress" data-stage={stage}>
    <div role="status">
      <strong>{labels[stage] || stage}</strong>
      <span>{message}</span>
      <b>{Math.round(percent)}%</b>
    </div>
    <div role="progressbar" aria-label="更新进度" aria-valuenow={percent} aria-valuemin={0} aria-valuemax={100}>
      <div style={{ width: percent + "%" }} />
    </div>
  </Card>;
}

function MirrorPicker({ settings, selected, disabled, save }: {
  settings: Routes; selected: string; disabled: boolean; save: (value: string) => void;
}) {
  const [results, setResults] = useState<RouteResult[]>(() => settings.fast_mirrors || []);
  const [testing, setTesting] = useState(false);
  const [error, setError] = useState("");
  const stream = useRef<EventSource | null>(null);
  useEffect(() => () => stream.current?.close(), []);
  const direct = settings.github_direct_mirror || "__github_direct__";
  const mirrors = [...new Set([direct, ...(settings.mirrors || []), selected])].filter(Boolean);
  function name(value: string) {
    if (!value || value === direct) return "GitHub 直连";
    try { return new URL(value).hostname; } catch { return value; }
  }
  function test() {
    if (stream.current) return;
    setError("");
    setTesting(true);
    setResults([]);
    const source = new EventSource("/api/update/test-mirrors");
    stream.current = source;
    function stop() {
      source.close();
      stream.current = null;
      setTesting(false);
    }
    source.onmessage = event => {
      let row: RouteResult | { done: boolean };
      try { row = JSON.parse(event.data); } catch { return; }
      if (!row || typeof row !== "object") return;
      if ("done" in row) {
        if (row.done) stop();
        return;
      }
      if (typeof row.mirror !== "string") return;
      const result = row;
      setResults(current => [...current.filter(r => r.mirror !== result.mirror), result]
        .sort((a, b) => Number(b.success) - Number(a.success) || a.latency - b.latency));
    };
    source.onerror = () => {
      stop();
      setError("测速连接中断，请重试");
    };
  }
  return <>
    <div className="mirror-picker">
      <select value={selected} aria-label="镜像选择" disabled={disabled} onChange={e => save(e.target.value)}>
        <option value="">自动选择最快镜像</option>
        {mirrors.map(value => <option key={value} value={value}>{name(value)}</option>)}
      </select>
      <Button variant="outline" size="sm" disabled={disabled || testing} onClick={test} title="测试所有下载线路">
        {testing ? <Loader2 className="animate-spin" /> : <Gauge />}{testing ? "测速中" : "测速"}
      </Button>
    </div>
    {error && <p className="release-error" role="alert">{error}</p>}
    {results.length ? <div className="mirror-results" aria-label="线路测速结果">
      {results.map(row => {
        const value = row.mirror || direct;
        const available = row.success && Number.isFinite(row.latency);
        return <button key={value} type="button" aria-pressed={selected === value} disabled={disabled || !available}
          title={row.error || name(value)} onClick={() => save(value)}>
          <span>{name(value)}</span>
          {selected === value && <Check size={14} />}
          <span>{available ? Math.round(row.latency * 1000) + " ms" : "不可用"}</span>
        </button>;
      })}
    </div> : !error && <p className="release-hint">
      {testing ? "正在测试下载线路…" : selected ? "更新将优先使用所选线路。" : "更新时自动测速，也可以手动指定下载线路。"}
    </p>}
  </>;
}

function UploadPanel({ disabled, uploading, submit }: {
  disabled: boolean; uploading: boolean; submit: (file: File, version: string, skip: boolean) => Promise<boolean>;
}) {
  const [file, setFile] = useState<File>();
  const [version, setVersion] = useState("");
  const [skip, setSkip] = useState(false);
  const [error, setError] = useState("");
  const picker = useRef<HTMLInputElement>(null);
  function choose(next?: File) {
    if (!next) return;
    const problem = !next.name.toLowerCase().endsWith(".zip") ? "请选择 ZIP 文件"
      : next.size > 512 * 1024 * 1024 ? "更新包不能超过 512 MB" : "";
    setFile(problem ? undefined : next);
    setError(problem);
  }
  async function upload() {
    if (file && await submit(file, version.trim(), skip)) {
      setFile(undefined);
      setVersion("");
      setSkip(false);
    }
  }
  return <Card className="release-action">
    <h2><FileArchive />本地更新包</h2>
    <input hidden ref={picker} type="file" accept=".zip" disabled={disabled} onChange={e => {
      choose(e.target.files?.[0]);
      e.target.value = "";
    }} />
    <div className="release-upload" onDragOver={e => e.preventDefault()} onDrop={e => {
      e.preventDefault();
      if (!disabled) choose(e.dataTransfer.files[0]);
    }}>
      <button type="button" onClick={() => picker.current?.click()} disabled={disabled} title={file?.name}>
        <Upload size={20} />
        <span><b>{file?.name || "选择 ZIP 更新包"}</b>
          <small>{file ? (file.size / 1048576).toFixed(2) + " MB" : "可拖放文件，最大 512 MB"}</small>
        </span>
      </button>
      {file && <Button size="icon-sm" variant="ghost" aria-label="移除更新包" disabled={disabled} onClick={() => setFile(undefined)}><X /></Button>}
    </div>
    {error && <p className="release-error" role="alert">{error}</p>}
    <Input aria-label="版本名称" placeholder="版本名称（可选）" disabled={disabled} value={version} onChange={e => setVersion(e.target.value)} />
    <label><input type="checkbox" checked={skip} disabled={disabled} onChange={e => setSkip(e.target.checked)} />本地更新时跳过备份</label>
    <Button variant="outline" disabled={!file || disabled} onClick={upload}>
      {uploading ? <Loader2 className="animate-spin" /> : <Upload />}{uploading ? "正在上传…" : "上传并更新"}
    </Button>
  </Card>;
}

export function UpdatePage() {
  const dialog = useAppDialog();
  const toast = useToast();
  const version = useUpdateData<Version>("version");
  const check = useUpdateData<CheckResult>("check");
  const logs = useUpdateData<Commit[]>("changelog");
  const routes = useUpdateData<Routes>("mirrors");
  const [mirror, setMirror] = useState<string>();
  const [saving, setSaving] = useState(false);
  const [skip, setSkip] = useState(false);
  const [pending, setPending] = useState<"start" | "upload" | null>(null);
  const [job, setJob] = useState(0);
  const refresh = useCallback(() => {
    version.refresh();
    check.refresh();
  }, [version.refresh, check.refresh]);
  const { progress, error: progressError, awaitingProgress } = useProgress(job, refresh);
  const updating = Boolean(progress?.is_updating || pending || awaitingProgress);
  const onlineDisabled = updating || saving;
  const selected = mirror ?? routes.data?.custom_mirror ?? "";
  const current = version.data?.version || version.data?.tag || version.data?.commit || check.data?.current_version;
  const latest = check.data?.latest_version;
  const timestamp = version.data?.update_time;
  const available = check.data?.has_update;
  const problem = check.error || check.data?.error || (available == null && !check.loading ? "未获取到版本信息" : "");
  const state = check.loading ? "checking" : problem ? "failed" : available ? "available" : "latest";
  const Status = { checking: Loader2, failed: CircleAlert, available: CloudDownload, latest: CheckCircle2 }[state];
  const entries = Array.isArray(logs.data) ? logs.data : [];

  async function saveMirror(value: string) {
    if (value === selected || onlineDisabled) return;
    setSaving(true);
    try {
      await api("/api/update/mirror", { method: "POST", body: JSON.stringify({ mirror: value }) });
      setMirror(value);
    } catch (error) {
      toast(errorMessage(error, "镜像保存失败"), { variant: "error" });
    } finally {
      setSaving(false);
    }
  }
  async function submit(action: "start" | "upload", body: string | FormData) {
    setPending(action);
    try {
      const result = await api("/api/update/" + action, { method: "POST", body });
      toast(String(result.message || "更新已开始"));
      setJob(value => value + 1);
      return true;
    } catch (error) {
      toast(errorMessage(error, action === "upload" ? "上传失败" : "更新启动失败"), { variant: "error" });
      return false;
    } finally {
      setPending(null);
    }
  }
  async function start(target = "") {
    const question = target ? "更新到版本 " + target.slice(0, 8) + "？" : "开始在线更新？";
    if (onlineDisabled || !(await dialog.confirm({
      title: "在线更新",
      description: question + "更新期间服务可能短暂不可用。" + (skip ? "本次将跳过备份。" : ""),
      confirmLabel: "开始更新",
    }))) return;
    await submit("start", JSON.stringify({
      ...(routes.data ? { mirror: selected } : {}),
      skip_backup: skip,
      ...(target ? { version: target } : {}),
    }));
  }
  async function upload(file: File, name: string, skipBackup: boolean) {
    if (updating || !(await dialog.confirm({
      title: "应用更新包",
      description: "使用 " + file.name + " 更新框架？" + (skipBackup ? "本次将跳过备份。" : ""),
      confirmLabel: "应用更新",
    }))) return false;
    const form = new FormData();
    form.append("file", file);
    if (name) form.append("version_name", name);
    form.append("skip_backup", String(skipBackup));
    return submit("upload", form);
  }

  return <section className="release-center">
    <Card className="release-overview">
      <div className="release-summary">
        <span className="release-icon"><Package /></span>
        <div><span>当前版本</span><VersionValue value={current} /></div>
        <ArrowRight size={18} />
        <div><span>最新版本</span><VersionValue value={problem ? undefined : latest} /></div>
        <span className="release-state" data-state={state} role="status">
          <Status size={15} className={check.loading ? "animate-spin" : ""} />
          {{ checking: "正在检查", failed: "检查失败", available: "有新版本", latest: "已是最新" }[state]}
        </span>
        <div className="release-time"><span><Clock3 size={14} />上次更新</span>
          <time>{timestamp && timestamp !== "unknown" ? timestamp : "暂无记录"}</time>
        </div>
        <Button variant="outline" size="sm" onClick={refresh} disabled={updating || check.loading || version.loading}>
          <RefreshCw className={check.loading ? "animate-spin" : ""} />检查更新
        </Button>
      </div>
      {version.error && <p className="release-error" role="alert">当前版本读取失败，{version.error}</p>}
      {problem && <p className="release-error" role="alert">{problem}</p>}
    </Card>
    {progress && <ProgressCard progress={progress} />}
    {progressError && <p className="release-error" role="alert">更新进度暂不可用，正在重试。{progressError}</p>}
    <div className="release-grid">
      <Card className="release-history">
        <header>
          <h2><History />更新日志{entries.length > 0 && <span>{entries.length}</span>}</h2>
          <Button asChild size="icon" variant="ghost">
            <a href="https://github.com/ElainaCore/Elaina_QQBot" target="_blank" rel="noopener noreferrer" aria-label="打开 GitHub 项目" title="打开 GitHub 项目"><Github /></a>
          </Button>
          <Button size="icon" variant="ghost" aria-label="刷新更新日志" title="刷新更新日志并检查更新"
            onClick={() => { logs.refresh(); refresh(); }} disabled={logs.loading || updating}>
            <RefreshCw className={logs.loading ? "animate-spin" : ""} />
          </Button>
        </header>
        {logs.error && <p className="release-error" role="alert">日志读取失败，{logs.error}</p>}
        {entries.length ? <ol className="release-timeline" aria-label="版本变更">
          {entries.map(item => {
            const active = !!item.sha && current?.startsWith(item.sha);
            return <li key={item.full_sha || item.sha} aria-current={active ? "true" : undefined}>
              <div className="release-meta">
                <code>{item.sha}</code>
                {active && <b>当前版本</b>}
                <time>{item.date}</time>
              </div>
              <p>{item.message || "未填写变更说明"}</p>
              <footer>
                <span>{item.author || "未知作者"}</span>
                <Button size="sm" variant="outline" disabled={onlineDisabled || !item.full_sha}
                  onClick={() => start(item.full_sha)}>更新到此版本</Button>
              </footer>
            </li>;
          })}
        </ol> : logs.loading ? <Busy /> : <div className="release-empty">
          <History size={28} />
          {logs.error ? "暂时无法获取版本变更" : "暂无更新日志"}
          <Button variant="outline" size="sm" onClick={logs.refresh}>重新加载</Button>
        </div>}
      </Card>
      <div className="release-actions">
        <Card className="release-action">
          <h2><CloudDownload />在线更新</h2>
          {routes.loading ? <Busy /> : routes.data ?
            <MirrorPicker settings={routes.data} selected={selected} disabled={onlineDisabled} save={saveMirror} />
            : <div className="release-error" role="alert">
              {routes.error || "无法读取镜像信息"} <button type="button" onClick={routes.refresh}>重试</button>
            </div>}
          <label><input type="checkbox" checked={skip} disabled={updating} onChange={e => setSkip(e.target.checked)} />在线更新时跳过备份</label>
          <Button disabled={onlineDisabled} onClick={() => start()}>
            {pending === "start" ? <Loader2 className="animate-spin" /> : <CloudDownload />}
            {state === "available" ? "一键更新到最新" : "开始在线更新"}
          </Button>
        </Card>
        <UploadPanel disabled={updating} uploading={pending === "upload"} submit={upload} />
      </div>
    </div>
  </section>;
}

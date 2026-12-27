import { useEffect, useMemo, useRef, useState } from "react";
import {
  Boxes, ChevronRight, CircleAlert, Code2, FileCode2, Plus, Puzzle, RefreshCw,
  Save, Search, SearchX, Settings2, Terminal, Trash2, Upload, Users, X,
} from "lucide-react";
import { api, type ApiData } from "@/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useAppDialog } from "@/components/ui/app-dialog";
import { Card } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { Sheet, SheetContent, SheetDescription, SheetTitle, SheetTrigger } from "@/components/ui/sheet";
import { ToggleSwitch } from "@/components/ui/toggle-switch";
import { useToast } from "@/components/ui/toast";
import { Busy, EditorBox, Notice, errorMessage } from "@/features/shared";
import "@/styles/plugins.css";

type ExtensionKind = "plugin" | "module";

type Editor = {
  path: string;
  name: string;
  content: string;
  format: string;
  kind: "source" | "config";
} | null;

function fileKey(file: ApiData) {
  const name = String(file.name || "");
  return name.endsWith(".py") ? name.slice(0, -3) : name;
}

function UploadButton({ kind, upload }: {
  kind: ExtensionKind;
  upload: (kind: ExtensionKind, file?: File) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const plugin = kind === "plugin";
  return <>
    <input
      hidden ref={input} type="file" accept={plugin ? ".py,.zip" : ".zip"}
      onChange={(event) => {
        upload(kind, event.currentTarget.files?.[0]);
        event.currentTarget.value = "";
      }}
    />
    <Button size="sm" variant="outline" onClick={() => input.current?.click()}>
      <Upload />{plugin ? "上传插件" : "上传模块"}
    </Button>
  </>;
}

export function PluginsPage() {
  const dialog = useAppDialog();
  const toast = useToast();
  const [plugins, setPlugins] = useState<ApiData[]>([]);
  const [modules, setModules] = useState<ApiData[]>([]);
  const [bots, setBots] = useState<string[]>([]);
  const [bindings, setBindings] = useState<Record<string, string[]>>({});
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [editor, setEditor] = useState<Editor>(null);
  const [search, setSearch] = useState("");
  const [fileView, setFileView] = useState<"main" | "all">("main");
  const [filter, setFilter] = useState<"all" | ExtensionKind>("all");
  const [savingBinding, setSavingBinding] = useState(false);
  const visiblePlugins = useMemo(() => {
    const query = search.trim().toLowerCase();
    return plugins.filter((item) => !query || JSON.stringify(item).toLowerCase().includes(query));
  }, [plugins, search]);
  const visibleModules = useMemo(() => {
    const query = search.trim().toLowerCase();
    return modules.filter((item) => !query || JSON.stringify(item).toLowerCase().includes(query));
  }, [modules, search]);

  const load = () => {
    setLoading(true);
    setLoadError("");
    return Promise.all([
      api<ApiData>("/api/plugins/scan-dirs"),
      api<ApiData>("/api/modules/scan"),
      api<ApiData>("/api/plugins/bots"),
    ])
      .then(([pluginData, moduleData, bindingData]) => {
        setPlugins(Array.isArray(pluginData.dirs) ? pluginData.dirs : []);
        setModules(Array.isArray(moduleData.modules) ? moduleData.modules : []);
        setBots(Array.isArray(bindingData.bots) ? bindingData.bots.map(String) : []);
        setBindings(bindingData.plugin_bots && typeof bindingData.plugin_bots === "object" ? bindingData.plugin_bots : {});
      })
      .catch((error) => setLoadError(errorMessage(error, "扫描扩展失败")))
      .finally(() => setLoading(false));
  };

  useEffect(() => { void load(); }, []);

  const toggle = async (kind: "plugin" | "module", item: ApiData, file?: ApiData) => {
    const name = String(kind === "plugin" ? item.directory : item.name);
    const enabled = file ? Boolean(file.enabled) : Boolean(item.enabled || item.persist_enabled);
    try {
      await api(kind === "plugin" ? "/api/plugins/toggle" : "/api/modules/toggle", {
        method: "POST",
        body: JSON.stringify({ name, file: file ? fileKey(file) : undefined, action: enabled ? "disable" : "enable" }),
      });
      toast(`${file ? file.name : name} 已${enabled ? "停用" : "启用"}`);
      await load();
    } catch (error) {
      toast(errorMessage(error, "启停失败"), { variant: "error" });
    }
  };

  const reload = async (name: string) => {
    try {
      const result = await api<ApiData>("/api/plugins/reload", { method: "POST", body: JSON.stringify({ name }) });
      toast(String(result.message || "插件已重载"));
      await load();
    } catch (error) {
      toast(errorMessage(error, "重载失败"), { variant: "error" });
    }
  };

  const readSource = async (file: ApiData) => {
    try {
      const data = await api<ApiData>("/api/plugins/read", { method: "POST", body: JSON.stringify({ path: file.path }) });
      setEditor({ path: String(file.path), name: String(file.name), content: String(data.content || ""), format: "python", kind: "source" });
    } catch (error) {
      toast(errorMessage(error, "读取源码失败"), { variant: "error" });
    }
  };

  const readConfig = async (file: ApiData) => {
    try {
      const data = await api<ApiData>("/api/config-file/read", { method: "POST", body: JSON.stringify({ path: file.path }) });
      setEditor({ path: String(file.path), name: String(file.name), content: String(data.raw || ""), format: String(data.format || file.format || "raw"), kind: "config" });
    } catch (error) {
      toast(errorMessage(error, "读取配置失败"), { variant: "error" });
    }
  };

  const openPluginConfig = async (plugin: ApiData) => {
    try {
      const data = await api<ApiData>("/api/plugins/config-files", { method: "POST", body: JSON.stringify({ name: plugin.directory }) });
      const file = Array.isArray(data.config_files) ? data.config_files[0] : null;
      if (file) await readConfig(file);
      else toast("该插件没有 YAML 或 JSON 配置文件", { variant: "info" });
    } catch (error) {
      toast(errorMessage(error, "读取配置失败"), { variant: "error" });
    }
  };

  const saveEditor = async () => {
    if (!editor) return;
    try {
      const path = editor.kind === "source" ? "/api/plugins/save" : "/api/config-file/save";
      const body = editor.kind === "source"
        ? { path: editor.path, content: editor.content }
        : { path: editor.path, content: editor.content, format: editor.format };
      const data = await api<ApiData>(path, { method: "POST", body: JSON.stringify(body) });
      toast(String(data.message || "文件已保存"));
    } catch (error) {
      toast(errorMessage(error, "保存失败"), { variant: "error" });
    }
  };

  const upload = async (kind: "plugin" | "module", file?: File) => {
    if (!file) return;
    const form = new FormData();
    form.append("file", file);
    if (kind === "plugin" && file.name.toLowerCase().endsWith(".py")) form.append("directory", "alone");
    try {
      const data = await api<ApiData>(kind === "plugin" ? "/api/plugins/upload" : "/api/modules/upload", { method: "POST", body: form });
      toast(String(data.message || "上传成功"));
      await load();
    } catch (error) {
      toast(errorMessage(error, "上传失败"), { variant: "error" });
    }
  };

  const createPlugin = async () => {
    const directory = await dialog.prompt({ title: "新建插件", description: "请输入插件目录名。", placeholder: "例如 hello_plugin", confirmLabel: "下一步" });
    if (!directory) return;
    const filename = await dialog.prompt({ title: "入口文件", description: `设置「${directory}」的入口文件名。`, defaultValue: "main.py", confirmLabel: "创建" });
    if (!filename) return;
    try {
      const data = await api<ApiData>("/api/plugins/create", { method: "POST", body: JSON.stringify({ directory, filename }) });
      toast(String(data.message || "插件已创建"));
      await load();
    } catch (error) {
      toast(errorMessage(error, "创建失败"), { variant: "error" });
    }
  };

  const uninstall = async (name: string, type: "plugin" | "module") => {
    if (!await dialog.confirm({ title: "卸载扩展", description: "卸载 " + name + "？扩展文件将被移除，数据目录会保留。", confirmLabel: "卸载", destructive: true })) return;
    try {
      const data = await api<ApiData>("/api/plugins/uninstall", { method: "POST", body: JSON.stringify({ name, type, keep_data: true }) });
      toast(String(data.message || "扩展已卸载"));
      await load();
    } catch (error) {
      toast(errorMessage(error, "卸载失败"), { variant: "error" });
    }
  };

  const updateBinding = async (key: string, bot: string, checked: boolean) => {
    const current = Array.isArray(bindings[key]) ? bindings[key] : [];
    const next = checked ? Array.from(new Set([...current, bot])) : current.filter((value) => value !== bot);
    const updated = { ...bindings, [key]: next };
    setSavingBinding(true);
    try {
      await api("/api/plugins/bots", { method: "POST", body: JSON.stringify({ plugin_bots: updated }) });
      setBindings(updated);
      toast("机器人绑定已保存");
    } catch (error) {
      toast(errorMessage(error, "绑定保存失败"), { variant: "error" });
    } finally {
      setSavingBinding(false);
    }
  };

  const pluginFiles = (plugin: ApiData) => {
    const files: ApiData[] = Array.isArray(plugin.files) ? plugin.files : [];
    if (fileView === "all") return files;
    const entry = files.find((file) => file.name === "main.py") ||
      files.find((file) => ["index.py", "app.py"].includes(file.name));
    return entry ? [entry] : files.slice(0, 1);
  };

  const botChoices = (key: string) => (
    <div className="plugin-bot-choices">
      {bots.map((bot) => (
        <label key={bot}>
          <input
            type="checkbox"
            checked={(bindings[key] || []).includes(bot)}
            disabled={loading || savingBinding}
            onChange={(event) => updateBinding(key, bot, event.target.checked)}
          />
          {bot}
        </label>
      ))}
    </div>
  );

  const pluginDetails = (plugin: ApiData, name: string) => <>
    {bots.length > 0 && <section>
      <h3><Users />绑定机器人</h3>
      <p>未选择时允许所有机器人使用，单个文件可另行指定。</p>
      {botChoices(name)}
    </section>}
    {plugin.commands?.length > 0 && <section>
      <h3><Terminal />已注册命令</h3>
      <div className="flex flex-wrap gap-1.5">
        {plugin.commands.map((command: ApiData, index: number) => (
          <Badge key={index} variant="secondary">{command.name || command.pattern || "命令"}</Badge>
        ))}
      </div>
    </section>}
    <section>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3><FileCode2 />插件文件</h3>
        <select aria-label="显示插件文件" value={fileView}
          onChange={(event) => setFileView(event.target.value as "main" | "all")}>
          <option value="main">仅显示主入口</option>
          <option value="all">显示全部文件</option>
        </select>
      </div>
      {pluginFiles(plugin).map((file) => (
        <div className="plugin-file" key={String(file.path || file.name)}>
          <div className="flex min-w-0 items-center gap-3">
            <Button className="min-w-0 flex-1 justify-start px-1" variant="ghost" size="sm" onClick={() => readSource(file)} title="查看代码">
              <Code2 className="text-primary" /><span className="truncate">{file.name}</span>
            </Button>
            <ToggleSwitch value={Boolean(file.enabled)} disabled={loading}
              onChange={() => toggle("plugin", plugin, file)} ariaLabel={file.name + " 启用状态"} />
          </div>
          {bots.length > 0 && botChoices(name + "/" + fileKey(file))}
        </div>
      ))}
      {!plugin.files?.length && <p>暂无插件文件</p>}
    </section>
  </>;

  const moduleDetails = (item: ApiData) => (
    <section>
      <h3><Settings2 />配置文件</h3>
      {item.config_files?.length ? item.config_files.map((file: ApiData) => (
        <Button key={String(file.path || file.name)} variant="outline" onClick={() => readConfig(file)}>
          <span className="min-w-0 flex-1 truncate text-left">{file.name}</span>
          <span className="text-xs uppercase text-muted-foreground">{file.format}</span>
          <ChevronRight />
        </Button>
      )) : <p>暂无配置文件</p>}
    </section>
  );

  const entry = (kind: ExtensionKind, item: ApiData) => {
    const plugin = kind === "plugin";
    const name = String(plugin ? item.directory : item.name);
    const displayName = String((plugin ? item.meta?.name : item.display_name) || name);
    const description = String(item.description || item.meta?.description || "");
    const version = item.version || item.meta?.version;
    const enabled = Boolean(item.enabled || item.persist_enabled);
    const label = plugin ? "插件" : "模块";
    const Icon = plugin ? Puzzle : Boxes;
    const actions = (
      <div className="plugin-actions">
        {(plugin || item.config_files?.[0]) && (
          <Button variant="ghost" size="icon-sm" title={"配置" + label} aria-label={"配置" + label}
            onClick={() => plugin ? openPluginConfig(item) : readConfig(item.config_files[0])}>
            <Settings2 />
          </Button>
        )}
        {plugin && (
          <Button variant="ghost" size="icon-sm" title="重载插件" aria-label="重载插件"
            disabled={loading} onClick={() => reload(name)}>
            <RefreshCw />
          </Button>
        )}
        {!item.is_system && (
          <Button variant="ghost" size="icon-sm" title={"卸载" + label} aria-label={"卸载" + label}
            className="plugin-remove" disabled={loading} onClick={() => uninstall(name, kind)}>
            <Trash2 />
          </Button>
        )}
        <ToggleSwitch value={enabled} disabled={loading} onChange={() => toggle(kind, item)}
          ariaLabel={displayName + " 启用状态"} />
      </div>
    );
    const state = item.error ? "加载失败" : item.enabled ? "运行中" : enabled ? "已启用" : "未启用";
    const status = <span className="plugin-status" data-state={item.error ? "error" : item.enabled ? "running" : "idle"}>{state}</span>;

    return (
      <Sheet key={kind + ":" + name}>
        <div className="plugin-row">
          <SheetTrigger className="plugin-inspect" title={"查看" + label + "详情"}>
            <span className="plugin-symbol" data-kind={kind}><Icon /></span>
            <span className="min-w-0 flex-1">
              <span className="flex min-w-0 items-center gap-2">
                <strong className="truncate" title={displayName}>{displayName}</strong>
                <span className="plugin-kind" data-kind={kind}>{item.is_system ? "系统插件" : label}</span>
                {version && <span className="plugin-version truncate">v{version}</span>}
              </span>
              <span className="mt-1 block truncate text-xs text-muted-foreground" title={description}>
                {description || (plugin ? "plugins/" : "modules/") + name}
              </span>
            </span>
            {status}
            <ChevronRight className="size-4 shrink-0 text-muted-foreground" />
          </SheetTrigger>
          {actions}
        </div>
        <SheetContent className="plugin-drawer sm:w-[min(92vw,32rem)]">
          <header>
            <span className="plugin-symbol" data-kind={kind}><Icon /></span>
            <div className="min-w-0">
              <SheetTitle>{displayName}</SheetTitle>
              <SheetDescription>
                {(plugin ? "plugins/" : "modules/") + name}{version ? " · v" + version : ""}
              </SheetDescription>
            </div>
          </header>
          <div className="plugin-drawer-body">
            {description && <p>{description}</p>}
            {item.error && <Notice text={String(item.error)} error />}
            {plugin ? pluginDetails(item, name) : moduleDetails(item)}
          </div>
          <footer>{status}{actions}</footer>
        </SheetContent>
      </Sheet>
    );
  };

  const filters = [
    ["all", "全部", visiblePlugins.length + visibleModules.length],
    ["plugin", "插件", visiblePlugins.length],
    ["module", "模块", visibleModules.length],
  ] as const;
  const matches = filters.find(([id]) => id === filter)![2];
  const filtered = Boolean(search.trim()) || filter !== "all";

  return (
    <section className="plugin-manager">
      <Card className="overflow-hidden">
        <div className="plugin-tools">
          <div className="plugin-filters" role="group" aria-label="按扩展类型筛选">
            {filters.map(([id, title, count]) => (
              <button key={id} aria-pressed={filter === id} onClick={() => setFilter(id)}>
                {title}<span>{count}</span>
              </button>
            ))}
          </div>
          <div className="plugin-search">
            <Search aria-hidden="true" />
            <Input aria-label="搜索插件或模块" value={search} onChange={(event) => setSearch(event.target.value)}
              placeholder="搜索插件或模块" />
            {search && <button aria-label="清空搜索" onClick={() => setSearch("")}><X /></button>}
          </div>
          <div className="plugin-imports">
            <UploadButton kind="plugin" upload={upload} />
            <UploadButton kind="module" upload={upload} />
            <Button size="sm" onClick={createPlugin}><Plus />新建插件</Button>
          </div>
          <Button className="plugin-refresh" size="icon-sm" variant="outline" disabled={loading}
            aria-label="刷新扩展列表" title="刷新" onClick={load}>
            <RefreshCw className={loading ? "animate-spin" : ""} />
          </Button>
        </div>
        {loadError && <div className="flex items-center gap-2 p-4 text-destructive" role="alert">
          <CircleAlert className="size-4 shrink-0" /><Notice text={loadError} error />
        </div>}
        <div aria-busy={loading}>
          {loading && !plugins.length && !modules.length && <Busy />}
          {filter !== "module" && visiblePlugins.map((item) => entry("plugin", item))}
          {filter !== "plugin" && visibleModules.map((item) => entry("module", item))}
          {!loading && !loadError && !matches && (
            <div className="plugin-empty" role="status">
              {filtered ? <SearchX /> : <Boxes />}
              <h3>{filtered ? "没有匹配的扩展" : "还没有安装扩展"}</h3>
              {filtered ? <Button size="sm" variant="outline" onClick={() => { setSearch(""); setFilter("all"); }}>
                清除筛选
              </Button> : <p>上传插件或模块，也可以新建一个插件。</p>}
            </div>
          )}
        </div>
      </Card>

      <Dialog open={Boolean(editor)} onOpenChange={(open) => { if (!open) setEditor(null); }}>
        <DialogContent className="plugin-editor max-w-[960px] sm:w-[min(94vw,960px)]">
          {editor && <>
            <div className="min-w-0 pr-8">
              <DialogTitle>{editor.kind === "source" ? "编辑代码" : "修改配置"} · {editor.name}</DialogTitle>
              <DialogDescription className="mt-1 break-all text-xs">
                {editor.path} · {editor.format.toUpperCase()}
              </DialogDescription>
            </div>
            <EditorBox value={editor.content} onChange={(content) => setEditor({ ...editor, content })} rows={24} />
            <div className="flex justify-end gap-2">
              <Button size="sm" variant="outline" onClick={() => setEditor(null)}>取消</Button>
              <Button size="sm" onClick={saveEditor}><Save />保存</Button>
            </div>
          </>}
        </DialogContent>
      </Dialog>
    </section>
  );
}

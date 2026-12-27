import {
  Fragment,
  Suspense,
  useCallback,
  useEffect,
  useState,
  useLayoutEffect,
  type ComponentType,
} from "react";
import {
  Bot,
  Boxes,
  Check,
  ChevronDown,
  ChevronRight,
  Database,
  Download,
  FileSliders,
  LayoutDashboard,
  Loader2,
  LogOut,
  Menu,
  Moon,
  PanelLeftClose,
  PanelLeftOpen,
  MessageSquare,
  Palette,
  PlugZap,
  PanelsTopLeft,
  Cable,
  RotateCw,
  Sun,
  Terminal,
} from "lucide-react";
import * as Popover from "@radix-ui/react-popover";
import { Button } from "@/components/ui/button";
import { useAppDialog } from "@/components/ui/app-dialog";
import { cn } from "@/lib/utils";
import { api, type ApiData } from "@/api";
import { applyColorTheme, COLOR_THEMES, storedColorTheme, type ColorThemeName } from "@/theme-colors";
import { Login, type Appearance } from "@/features/login";
import { Sheet, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { BotPortrait } from "@/components/bot-portrait";
import { botValue, botName, isOnline } from "@/lib/bots";
import { OverviewPage } from "@/pages";
import { Busy } from "@/features/shared";
import {
  AccessCenterPage,
  LogsPage,
  ConfigPage,
  DatabasePage,
  ExtensionsPage,
  MessagesPage,
  PluginsPage,
  UpdatePage,
} from "@/feature-pages";

export type Page =
  | "overview"
  | "access"
  | "messages"
  | "plugins"
  | "config"
  | "database"
  | "update"
  | "extensions"
  | "logs";
type Icon = ComponentType<{ className?: string }>;

const navigation: Array<{
  id: Page;
  label: string;
  detail: string;
  icon: Icon;
}> = [
  {
    id: "overview",
    label: "仪表盘",
    detail: "运行概况与资源监控",
    icon: LayoutDashboard,
  },
  {
    id: "access",
    label: "接入中心",
    detail: "QQ 账号与 OneBot 接入",
    icon: PlugZap,
  },
  {
    id: "logs",
    label: "日志记录",
    detail: "消息、事件与运行日志",
    icon: Terminal,
  },
  {
    id: "messages",
    label: "消息列表",
    detail: "会话、历史与发送",
    icon: MessageSquare,
  },
  {
    id: "plugins",
    label: "插件模块",
    detail: "扩展管理与热重载",
    icon: Boxes,
  },
  {
    id: "extensions",
    label: "扩展页面",
    detail: "插件提供的面板页面",
    icon: PanelsTopLeft,
  },
  {
    id: "database",
    label: "数据库",
    detail: "查看表与执行查询",
    icon: Database,
  },
  {
    id: "config",
    label: "框架配置",
    detail: "编辑 settings.yaml",
    icon: FileSliders,
  },
  { id: "update", label: "框架更新", detail: "版本检查与升级", icon: Download },
];

function currentPage(): Page {
  const segment = window.location.pathname
    .replace(/^\/web\/?/, "")
    .split("/")[0];
  if (["processes", "bots", "connections"].includes(segment)) return "access";
  return navigation.some((item) => item.id === segment)
    ? (segment as Page)
    : "overview";
}

function usePage() {
  const [page, setPage] = useState<Page>(currentPage);
  const navigate = useCallback((next: Page) => {
    const suffix = next === "overview" ? "" : next + "/";
    window.history.pushState({}, "", "/web/" + suffix);
    setPage(next);
  }, []);
  useEffect(() => {
    const onPopState = () => setPage(currentPage());
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);
  return [page, navigate] as const;
}

export function Logo({ className }: { className?: string }) {
  return (
    <div
      className={cn(
        "flex size-10 items-center justify-center overflow-hidden",
        className,
      )}
    >
      <img
        src="/web/favicon.png"
        alt="ElainaBot"
        className="size-9 object-contain"
      />
    </div>
  );
}

function Sidebar({
  page,
  navigate,
  close,
  collapsed = false,
  extensionPages,
  selectedExtension,
  extensionLoading,
  onSelectExtension,
}: {
  page: Page;
  navigate: (next: Page) => void;
  close?: () => void;
  collapsed?: boolean;
  extensionPages: ApiData[];
  selectedExtension: string;
  extensionLoading: boolean;
  onSelectExtension: (key: string) => void;
}) {
  const [extensionPickerOpen, setExtensionPickerOpen] = useState(false);

  return (
    <aside data-collapsed={collapsed} className="panel-sidebar">
      <div className="sidebar-brand">
        <Logo className="brand-logo" />
        {!collapsed && <strong>ElainaBot</strong>}
      </div>
      <nav aria-label="主导航">
        {navigation.map(({ id, label, detail, icon: NavIcon }) => (
          <Fragment key={id}>
            {["overview", "plugins", "database"].includes(id) && (
              <div className="nav-caption">
                {id === "overview" ? "运行管理" : id === "plugins" ? "插件与扩展" : "系统维护"}
              </div>
            )}
            <div className={cn("panel-nav-item", page === id && "is-active")}>
              <button
                type="button"
                aria-current={page === id ? "page" : undefined}
                aria-label={label}
                title={collapsed ? label : detail}
                onClick={() => { navigate(id); close?.(); }}
              >
                <NavIcon className="size-[18px]" />
                {!collapsed && label}
              </button>
              {id === "extensions" && !collapsed && (
                <Popover.Root open={extensionPickerOpen} onOpenChange={setExtensionPickerOpen}>
                  <Popover.Trigger asChild>
                    <button
                      type="button"
                      className="mr-2 grid size-8 shrink-0 self-center place-items-center rounded-md text-muted-foreground transition-colors hover:bg-background/80 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40"
                      aria-label="选择扩展页面"
                      title="选择扩展页面"
                    >
                      <ChevronRight className="size-4" />
                    </button>
                  </Popover.Trigger>
                  <Popover.Portal>
                    <Popover.Content
                      side={close ? "bottom" : "right"}
                      align={close ? "end" : "start"}
                      sideOffset={8}
                      collisionPadding={12}
                      className="z-[70] w-60 max-w-[var(--radix-popover-content-available-width)] rounded-lg border border-border bg-popover p-2 text-popover-foreground shadow-lg outline-none"
                    >
                      <div className="px-2 pb-2 pt-1 text-xs font-medium text-muted-foreground">选择扩展页面</div>
                      <div className="max-h-72 space-y-1 overflow-y-auto">
                        {extensionLoading ? (
                          <div className="flex items-center gap-2 px-2 py-2 text-xs text-muted-foreground">
                            <Loader2 className="size-3.5 animate-spin" />
                            正在读取扩展…
                          </div>
                        ) : extensionPages.length ? (
                          extensionPages.map((extension, index) => {
                            const key = String(extension.key || index);
                            const extensionLabel = String(extension.label || extension.title || extension.name || extension.key);
                            const active = key === selectedExtension;
                            return (
                              <button
                                key={key}
                                type="button"
                                onClick={() => {
                                  onSelectExtension(key);
                                  setExtensionPickerOpen(false);
                                }}
                                className={cn(
                                  "flex w-full min-w-0 items-center gap-2 rounded-md px-2 py-2 text-left text-sm transition-colors hover:bg-accent hover:text-accent-foreground",
                                  active && "bg-accent text-accent-foreground",
                                )}
                              >
                                <span className="min-w-0 flex-1 truncate">{extensionLabel}</span>
                                {active && <Check className="size-4 shrink-0 text-primary" />}
                              </button>
                            );
                          })
                        ) : (
                          <div className="px-2 py-2 text-xs text-muted-foreground">暂无扩展页面</div>
                        )}
                      </div>
                    </Popover.Content>
                  </Popover.Portal>
                </Popover.Root>
              )}
            </div>
          </Fragment>
        ))}
      </nav>
      {!collapsed && (
        <div className="sidebar-footer">
          <Cable className="size-4" /> OneBot v11
          <span>© Elaina Core</span>
        </div>
      )}
    </aside>
  );
}

function BotSelector({
  bots,
  value,
  loading,
  onChange,
}: {
  bots: ApiData[];
  value: string;
  loading: boolean;
  onChange: (value: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const selected = bots.find((bot) => botValue(bot) === value);
  const label = selected ? botName(selected) : bots.length ? "全部机器人" : "暂无机器人";


  return (
    <Popover.Root open={open} onOpenChange={setOpen}>
      <Popover.Trigger asChild>
        <button
          type="button"
          className="bot-selector"
          aria-label="选择机器人"
          title="选择机器人"
        >
          {loading ? (
            <Loader2 className="size-4 shrink-0 animate-spin text-muted-foreground" />
          ) : selected ? (
            <BotPortrait bot={selected} size={24} />
          ) : (
            <span className="grid size-6 shrink-0 place-items-center rounded-full bg-primary/10 text-primary"><Bot className="size-3.5" /></span>
          )}
          <span className="min-w-0 flex-1 truncate">{label}</span>
          <ChevronDown className="size-3.5 shrink-0 text-muted-foreground" />
        </button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content sideOffset={8} align="start" collisionPadding={12} className="z-[80] w-[min(290px,calc(100vw-24px))] rounded-lg border border-border bg-popover p-2 text-popover-foreground shadow-lg outline-none">
          <div className="px-2 pb-2 pt-1 text-xs font-medium text-muted-foreground">选择机器人</div>
          <div className="max-h-72 space-y-1 overflow-y-auto overscroll-contain">
            {bots.length > 1 && (
              <button type="button" onClick={() => { onChange(""); setOpen(false); }} className={cn("flex w-full min-w-0 items-center gap-2 rounded-md px-2 py-2 text-left text-sm transition-colors hover:bg-accent", !value && "bg-accent")}>
                <span className="grid size-8 shrink-0 place-items-center rounded-full bg-primary/10 text-primary"><Bot className="size-4" /></span>
                <span className="min-w-0 flex-1"><span className="block truncate font-medium">全部机器人</span><span className="block text-xs text-muted-foreground">{bots.length} 个接入账号</span></span>
                {!value && <Check className="size-4 shrink-0 text-primary" />}
              </button>
            )}
            {bots.map((bot, index) => {
              const id = botValue(bot);
              const active = id === value || (bots.length === 1 && !value);
              return (
                <button key={id || index} type="button" disabled={!id} onClick={() => { onChange(id); setOpen(false); }} className={cn("flex w-full min-w-0 items-center gap-2 rounded-md px-2 py-2 text-left text-sm transition-colors hover:bg-accent disabled:opacity-50", active && "bg-accent")}>
                  <BotPortrait bot={bot} size={32} />
                  <span className="min-w-0 flex-1"><span className="block truncate font-medium">{botName(bot)}</span><span className="block truncate text-xs text-muted-foreground">{id || "等待登录"}</span></span>
                  <span className={cn("size-2 shrink-0 rounded-full", isOnline(bot) ? "bg-emerald-500" : "bg-muted-foreground/35")} />
                  {active && <Check className="size-4 shrink-0 text-primary" />}
                </button>
              );
            })}
            {!loading && !bots.length && <div className="px-2 py-5 text-center text-xs text-muted-foreground">暂无可选择的机器人</div>}
          </div>
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}

function ThemeColorPicker({ value, onChange }: { value: ColorThemeName; onChange: (value: ColorThemeName) => void }) {
  return (
    <Popover.Root>
      <Popover.Trigger asChild>
        <Button variant="ghost" size="icon" aria-label="更换主题颜色" title="更换主题颜色"><Palette className="size-4" /></Button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content sideOffset={8} align="end" collisionPadding={12} className="z-[80] w-[min(280px,calc(100vw-24px))] rounded-lg border border-border bg-popover p-2 text-popover-foreground shadow-lg outline-none">
          <div className="px-2 pb-2 pt-1 text-xs font-medium text-muted-foreground">主题颜色</div>
          <div className="grid max-h-[min(360px,70dvh)] grid-cols-2 gap-1 overflow-y-auto overscroll-contain">
            {(Object.entries(COLOR_THEMES) as Array<[ColorThemeName, (typeof COLOR_THEMES)[ColorThemeName]]>).map(([key, theme]) => (
              <button key={key} type="button" aria-pressed={value === key} onClick={() => onChange(key)} className={cn("flex min-w-0 items-center gap-2 rounded-md px-2.5 py-2 text-left text-xs transition-colors hover:bg-accent", value === key && "bg-accent font-semibold text-primary")}>
                <span className="size-3.5 shrink-0 rounded-full border border-black/10" style={{ background: theme.accent }} />
                <span className="min-w-0 flex-1 truncate">{theme.name}</span>
                {value === key && <Check className="size-3.5 shrink-0" />}
              </button>
            ))}
          </div>
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}

function Shell({
  page,
  navigate,
  logout,
  dark,
  onMode,
}: {
  page: Page;
  navigate: (next: Page) => void;
  logout: () => void;
  dark: boolean;
  onMode: (mode: Appearance) => void;
}) {
  const [mobileOpen, setMobileOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => localStorage.getItem("elaina_sidebar") === "collapsed");
  const [botsError, setBotsError] = useState("");
  const [bots, setBots] = useState<ApiData[]>([]);
  const [botsLoading, setBotsLoading] = useState(true);
  const [selectedBot, setSelectedBot] = useState(() => window.localStorage.getItem("elainaqq_bot") || "");
  const [colorTheme, setColorTheme] = useState<ColorThemeName>(storedColorTheme);
  const [extensionPages, setExtensionPages] = useState<ApiData[]>([]);
  const [selectedExtension, setSelectedExtension] = useState(() => window.localStorage.getItem("elaina_extension_page") || "");
  const [extensionLoading, setExtensionLoading] = useState(true);
  const [extensionNotice, setExtensionNotice] = useState("");
  const dialog = useAppDialog();
  const current = navigation.find((item) => item.id === page)!;
  const fullBleed = page === "extensions";
  const loadBots = useCallback(async (showLoading = true) => {
    if (showLoading) setBotsLoading(true);
    try {
      const data = await api<ApiData>("/api/bots");
      const nextBots = Array.isArray(data.bots) ? data.bots : [];
      setBots(nextBots);
      setBotsError("");
      setSelectedBot((currentValue) => {
        if (currentValue && nextBots.some((bot) => botValue(bot) === currentValue)) return currentValue;
        const renamed = nextBots.find((bot) => String(bot.bot_id || "") === currentValue);
        const nextValue = renamed ? botValue(renamed) : nextBots.length === 1 ? botValue(nextBots[0]) : "";
        if (nextValue) window.localStorage.setItem("elainaqq_bot", nextValue);
        else window.localStorage.removeItem("elainaqq_bot");
        return nextValue;
      });
    } catch (cause) {
      setBotsError(cause instanceof Error ? cause.message : "账号状态获取失败");
    } finally {
      if (showLoading) setBotsLoading(false);
    }
  }, []);
  const selectBot = useCallback((value: string) => {
    setSelectedBot(value);
    if (value) window.localStorage.setItem("elainaqq_bot", value);
    else window.localStorage.removeItem("elainaqq_bot");
  }, []);
  const selectColorTheme = (value: ColorThemeName) => {
    setColorTheme(value);
    window.localStorage.setItem("elainaqq_theme", value);
  };
  const restart = async () => {
    if (!await dialog.confirm({ title: "重启框架", description: "重启 ElainaBot？Web 面板会短暂断开。", confirmLabel: "重启", destructive: true })) return;
    try {
      await api<ApiData>("/api/bot/restart", { method: "POST" });
    } catch {
      // 重启通常会立即断开连接，失败时不阻塞用户继续操作。
    }
  };
  useEffect(() => {
    applyColorTheme(colorTheme);
  }, [colorTheme]);
  useEffect(() => {
    const desktop = window.matchMedia("(min-width: 1024px)");
    const close = () => { if (desktop.matches) setMobileOpen(false); };
    desktop.addEventListener("change", close);
    return () => desktop.removeEventListener("change", close);
  }, []);
  useEffect(() => {
    void loadBots();
    const timer = window.setInterval(() => {
      if (!document.hidden) void loadBots(false);
    }, 5000);
    return () => window.clearInterval(timer);
  }, [loadBots]);
  useEffect(() => {
    let active = true;
    setExtensionLoading(true);
    setExtensionNotice("");
    api<ApiData>("/api/web-pages")
      .then((data) => {
        if (!active) return;
        const nextPages = Array.isArray(data.pages) ? data.pages : [];
        setExtensionPages(nextPages);
        setSelectedExtension((currentKey) => {
          const nextKey = nextPages.some((item: ApiData) => String(item.key) === currentKey)
            ? currentKey
            : String(nextPages[0]?.key || "");
          if (nextKey) window.localStorage.setItem("elaina_extension_page", nextKey);
          else window.localStorage.removeItem("elaina_extension_page");
          return nextKey;
        });
      })
      .catch((error) => {
        if (active) setExtensionNotice(error instanceof Error ? error.message : "扩展页面读取失败");
      })
      .finally(() => {
        if (active) setExtensionLoading(false);
      });
    return () => { active = false; };
  }, []);
  const selectExtension = (key: string) => {
    setSelectedExtension(key);
    if (key) window.localStorage.setItem("elaina_extension_page", key);
    navigate("extensions");
    setMobileOpen(false);
  };
  const sidebarProps = {
    page, navigate, extensionPages, selectedExtension, extensionLoading, onSelectExtension: selectExtension,
  };
  const overview = (
    <OverviewPage navigate={navigate} selectedBot={selectedBot} selectBot={selectBot} bots={bots} botsLoading={botsLoading} botsError={botsError}
      onRefreshBots={() => loadBots(false)} />
  );
  const content =
    page === "overview" ? (
      overview
    ) : page === "access" ? (
      <AccessCenterPage />
    ) : page === "messages" ? (
      <MessagesPage
        bots={bots}
        selectedBot={selectedBot}
        botsLoading={botsLoading}
        onRefreshBots={() => void loadBots()}
      />
    ) : page === "plugins" ? (
      <PluginsPage />
    ) : page === "config" ? (
      <ConfigPage />
    ) : page === "database" ? (
      <DatabasePage />
    ) : page === "update" ? (
      <UpdatePage />
    ) : page === "extensions" ? (
      <ExtensionsPage pages={extensionPages} selectedKey={selectedExtension} loading={extensionLoading} notice={extensionNotice} />
    ) : page === "logs" ? (
      <LogsPage />
    ) : (
      overview
    );

  return (
    <div className="panel-shell">
      <div className="hidden lg:block">
        <Sidebar {...sidebarProps} collapsed={sidebarCollapsed} />
      </div>
      <Sheet open={mobileOpen} onOpenChange={setMobileOpen}>
        <SheetContent side="left" aria-describedby={undefined} className="mobile-nav">
          <SheetTitle className="sr-only">主导航</SheetTitle>
          <Sidebar {...sidebarProps} close={() => setMobileOpen(false)} />
        </SheetContent>
      </Sheet>
      <div className="panel-body">
        <header className="panel-topbar">
          <div className="topbar-start">
            <Button variant="ghost" size="icon" className="lg:hidden" aria-label="打开导航" onClick={() => setMobileOpen(true)}>
              <Menu className="size-5" />
            </Button>
            <Button variant="ghost" size="icon" className="hidden lg:inline-flex"
              onClick={() => {
                setSidebarCollapsed(!sidebarCollapsed);
                localStorage.setItem("elaina_sidebar", sidebarCollapsed ? "expanded" : "collapsed");
              }}
              aria-label={sidebarCollapsed ? "展开导航" : "收起导航"}
              title={sidebarCollapsed ? "展开导航" : "收起导航"}>
              {sidebarCollapsed ? <PanelLeftOpen /> : <PanelLeftClose />}
            </Button>
            <span className="bar-divider" />
            <BotSelector bots={bots} value={selectedBot} loading={botsLoading} onChange={selectBot} />
            <span role="status" className={cn("panel-connection", botsError && "is-error", botsLoading && "is-pending")}
              title={botsError || "面板服务连接状态"}>
              {botsLoading ? "连接中" : botsError ? "连接异常" : "面板已连接"}
            </span>
          </div>
          <div className="topbar-actions">
            <Button variant="ghost" size="icon" onClick={() => onMode(dark ? "light" : "dark")}
              aria-label="切换深浅色模式" title={dark ? "切换到浅色" : "切换到深色"}>
              {dark ? <Sun /> : <Moon />}
            </Button>
            <ThemeColorPicker value={colorTheme} onChange={selectColorTheme} />
            <span className="bar-divider" />
            <Button variant="ghost" size="icon" onClick={() => void restart()} aria-label="重启框架" title="重启框架">
              <RotateCw />
            </Button>
            <Button variant="ghost" size="icon" onClick={logout} aria-label="退出登录" title="退出登录">
              <LogOut />
            </Button>
          </div>
        </header>
        <main key={page} data-page={page} className={cn("panel-main", fullBleed ? "overflow-hidden" : "overflow-y-auto")}>
          <div className="workspace-content">
            {!fullBleed && page !== "overview" && (
              <div className="workspace-heading">
                <span className="page-icon"><current.icon className="size-5" /></span>
                <div>
                  <h1>{current.label}</h1>
                  <p>{current.detail}</p>
                </div>
              </div>
            )}
            <Suspense fallback={<Busy />}>{content}</Suspense>
          </div>
        </main>
      </div>
    </div>
  );
}

export default function App() {
  const [authed, setAuthed] = useState<boolean | null>(null);
  const [page, navigate] = usePage();
  const [mode, setMode] = useState<Appearance>(() => {
    const saved = localStorage.getItem("elaina_appearance_mode");
    return saved === "light" || saved === "dark" ? saved : "auto";
  });
  const [systemDark, setSystemDark] = useState(() => window.matchMedia("(prefers-color-scheme: dark)").matches);
  const dark = mode === "dark" || (mode === "auto" && systemDark);
  const chooseMode = (next: Appearance) => {
    setMode(next);
    localStorage.setItem("elaina_appearance_mode", next);
  };
  useLayoutEffect(() => {
    applyColorTheme(storedColorTheme());
    document.documentElement.classList.toggle("dark", dark);
    document.documentElement.classList.toggle("light", !dark);
    document.querySelector('meta[name="theme-color"]')?.setAttribute("content", dark ? "#131923" : "#f4f6fb");
  }, [dark]);
  useEffect(() => {
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    const sync = () => setSystemDark(media.matches);
    media.addEventListener("change", sync);
    api("/api/auth/check").then(() => setAuthed(true)).catch(() => setAuthed(false));
    return () => media.removeEventListener("change", sync);
  }, []);
  const logout = async () => {
    await api("/api/auth/logout", { method: "POST" }).catch(() => undefined);
    setAuthed(false);
  };
  if (authed === null) {
    return (
      <main className="flex min-h-[100dvh] items-center justify-center bg-background">
        <Loader2 className="size-5 animate-spin text-primary" />
      </main>
    );
  }
  return authed ? (
    <Shell page={page} navigate={navigate} logout={logout} dark={dark} onMode={chooseMode} />
  ) : (
    <Login onAuthed={() => setAuthed(true)} dark={dark} mode={mode} onMode={chooseMode} />
  );
}

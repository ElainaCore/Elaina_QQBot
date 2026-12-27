import { lazy } from "react";

export const DatabasePage = lazy(() => import("@/features/database-page").then(m => ({ default: m.DatabasePage })));
export const UpdatePage = lazy(() => import("@/features/update-page").then(m => ({ default: m.UpdatePage })));
export const LogsPage = lazy(() => import("@/features/admin-pages").then(m => ({ default: m.LogsPage })));
export const MessagesPage = lazy(() => import("@/features/social-pages").then(m => ({ default: m.MessagesPage })));
export const PluginsPage = lazy(() => import("@/features/plugins-page").then(m => ({ default: m.PluginsPage })));
export const AccessCenterPage = lazy(() => import("@/access-page").then(m => ({ default: m.AccessCenterPage })));
export const ConfigPage = lazy(() => import("@/features/basic-pages").then(m => ({ default: m.ConfigPage })));
export const ExtensionsPage = lazy(() => import("@/features/basic-pages").then(m => ({ default: m.ExtensionsPage })));

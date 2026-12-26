import type { RouteRecordRaw } from "vue-router";
import { createRouter, createWebHistory } from "vue-router";
import Home from "../views/Home.vue";
import { useAuthStore } from "../stores/auth";

const SubmitPlugin = () => import("../views/SubmitPlugin.vue");
const Setup = () => import("../views/Setup.vue");
const Settings = () => import("../views/Settings.vue");
const PersonalSettings = () => import("../views/PersonalSettings.vue");
const Notifications = () => import("../views/Notifications.vue");
const AdminLogin = () => import("../views/AdminLogin.vue");
const RestDocs = () => import("../views/RestDocs.vue");
const PluginDetailsPage = () => import("../views/PluginDetailsPage.vue");
const AuthorPage = () => import("../views/AuthorPage.vue");
const PluginWorkbench = () => import("../views/PluginWorkbenchPage.vue");
const NotFound = () => import("../views/NotFound.vue");

const routes: RouteRecordRaw[] = [
  {
    path: "/plugin/:username/:name",
    name: "PluginDetails",
    component: PluginDetailsPage,
    props: true,
  },
  {
    path: "/author/:username",
    name: "AuthorPage",
    component: AuthorPage,
    props: true,
  },
  {
    path: "/",
    name: "Home",
    component: Home,
  },
  {
    path: "/setup",
    name: "Setup",
    component: Setup,
    meta: { noindex: true },
  },
  {
    path: "/submit",
    name: "SubmitPlugin",
    component: SubmitPlugin,
    beforeEnter(to) {
      const mode = to.query.mode;
      if (mode === "git" || mode === "zip") return true;
      return {
        name: "SubmitPlugin",
        query: { ...to.query, mode: "git" },
        hash: to.hash,
        replace: true,
      };
    },
  },
  {
    path: "/settings",
    redirect: "/admin/settings",
    meta: { noindex: true },
  },
  {
    path: "/settings/personal",
    name: "PersonalSettings",
    component: PersonalSettings,
    meta: { noindex: true },
  },
  {
    path: "/notifications",
    name: "Notifications",
    component: Notifications,
    meta: { noindex: true },
  },
  {
    path: "/plugin-workbench",
    name: "PluginWorkbench",
    component: PluginWorkbench,
    meta: { requiresAuth: true, noindex: true },
  },
  {
    path: "/admin",
    name: "AdminLogin",
    component: AdminLogin,
    meta: { noindex: true },
  },
  {
    path: "/admin/settings",
    name: "AdminSettings",
    component: Settings,
    meta: { noindex: true },
  },
  {
    path: "/admin/plugins",
    name: "AdminPlugins",
    redirect: { name: "PluginWorkbench" },
    meta: { noindex: true },
  },
  {
    path: "/docs/rest",
    name: "RestDocs",
    component: RestDocs,
  },
  {
    path: "/:pathMatch(.*)*",
    name: "NotFound",
    component: NotFound,
    meta: { noindex: true },
  },
];

const router = createRouter({
  history: createWebHistory(),
  routes,
  scrollBehavior(to, from, savedPosition) {
    if (to.path === from.path && !savedPosition) return false;
    return new Promise((resolve) => {
      window.requestAnimationFrame(() =>
        window.requestAnimationFrame(() => {
          resolve(savedPosition || { left: 0, top: 0 });
        }),
      );
    });
  },
});

router.beforeEach(async (to) => {
  if (!to.meta.requiresAuth) return true;
  const store = useAuthStore();
  await store.loadCurrentUser();
  if (store.currentUser) return true;
  return { name: "Home", query: { login: "required", redirect: to.fullPath } };
});

export default router;

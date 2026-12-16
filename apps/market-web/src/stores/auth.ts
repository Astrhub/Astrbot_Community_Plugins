import { computed, onScopeDispose, ref, shallowRef } from "vue";
import { defineStore } from "pinia";
import type { OAuthIdentity, OAuthProviderKey, User, UserSession } from "@/types";
import {
  clearUserPreviewEntry,
  isUserPreviewStorageEvent,
  readCachedUserPreview,
  writeUserPreviewEntry,
  type UserPreviewCacheEntry,
} from "@/utils/bootstrapCache";
import {
  parseUser,
  parseLoginResponse,
  parsePasswordChangeResponse,
  parseAvatarResponse,
  parseUnbindOAuthResponse,
  parseEmailChangeVerifyResponse,
  parseEmailChangeRequestResponse,
  parsePasswordResetVerifyResponse,
  emailRegisterCodeResponseSchema,
  passwordResetCodeResponseSchema,
  parseOAuthIdentitiesResponse,
  parseSessionListResponse,
  parseSessionRevokeResponse,
  parseRevokeOthersResponse,
  type EmailChangeRequestResult,
} from "@/schemas/user";
import { requireMarketResponse } from "@/schemas/plugin";
import { API_BASE_URL, apiErrorMessage } from "@/utils/apiConfig";

const AUTH_SESSION_LOCK_NAME = "astrhub_auth_session";
const AUTH_SYNC_CHANNEL_NAME = "astrhub_auth_sync_v1";

const AUTH_SESSION_BUSY_MESSAGE = "登录状态正在变化，请稍后重试";

const MAX_SUPERSEDED_FOLLOW_HOPS = 8;

function withAuthSessionLock<T>(
  task: () => Promise<T>,
  options: { ifAvailable?: boolean } = {},
): Promise<T> {
  const locks = typeof navigator === "undefined" ? undefined : navigator.locks;
  if (!locks || typeof locks.request !== "function") return task();
  if (!options.ifAvailable) {
    return locks.request(AUTH_SESSION_LOCK_NAME, { mode: "exclusive" }, () => task());
  }
  return locks.request(AUTH_SESSION_LOCK_NAME, { mode: "exclusive", ifAvailable: true }, (lock) => {
    if (!lock) return Promise.reject(new Error(AUTH_SESSION_BUSY_MESSAGE));
    return task();
  });
}

type CurrentUserConfirmation =
  | {
      status: "user";
      user: User;
      previewChange: UserPreviewCacheEntry;
      sessionEpoch: number;
      sessionUserId: string;
    }
  | {
      status: "signed-out";
      previewChange: UserPreviewCacheEntry;
      sessionEpoch: number;
      sessionUserId: string;
    }
  | { status: "superseded"; seq: number }
  | { status: "unconfirmed"; sessionEpoch: number; sessionUserId: string };

export const useAuthStore = defineStore("auth", () => {
  const apiBaseUrl = API_BASE_URL;

  const authEpoch = ref(0);
  const identityConfirmationSeq = ref(0);
  let explicitLoginEpoch = 0;
  let identitySyncChannel: BroadcastChannel | null = null;
  let lastIdentityConfirmation: {
    seq: number;
    result: CurrentUserConfirmation;
  } | null = null;
  const supersededRequestWaiters = new Set<{
    seq: number;
    resolve: (result: CurrentUserConfirmation) => void;
  }>();
  let loadCurrentUserHandle: {
    seq: number;
    epoch: number;
    promise: Promise<CurrentUserConfirmation>;
  } | null = null;
  let loadCurrentUserSeq = 0;
  const currentUser = ref<User | null>(null);
  const currentUserPreview = shallowRef(readCachedUserPreview());
  const currentUserError = shallowRef("");
  let currentUserLoaded = false;

  async function uploadMyAvatar(file: File): Promise<User> {
    const epoch = authEpoch.value;
    const form = new FormData();
    form.append("file", file);
    const response = await fetch(`${apiBaseUrl}/v1/me/avatar`, {
      method: "POST",
      credentials: "include",
      body: form,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "上传头像失败");
    const receipt = parseAvatarResponse(data);
    if (!receipt) rejectInvalidReceipt();
    const parsed = receipt.user;
    if (epoch === authEpoch.value) void adoptCurrentUser(parsed);
    return parsed;
  }

  async function deleteMyAvatar(): Promise<User> {
    const epoch = authEpoch.value;
    const response = await fetch(`${apiBaseUrl}/v1/me/avatar`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "清除头像失败");
    const receipt = parseAvatarResponse(data);
    if (!receipt) rejectInvalidReceipt();
    const parsed = receipt.user;
    if (epoch === authEpoch.value) void adoptCurrentUser(parsed);
    return parsed;
  }

  function currentUserId(): string {
    return currentUser.value ? String(currentUser.value.id) : "";
  }

  function adoptCurrentUser(user: User): UserPreviewCacheEntry {
    if (currentUserId() !== String(user.id)) authEpoch.value += 1;
    currentUser.value = user;
    const entry = writeUserPreviewEntry(user);
    currentUserPreview.value = entry.preview;
    currentUserError.value = "";
    currentUserLoaded = true;
    return entry;
  }

  function notifyIdentityChangedAfterPreviewChange(previewChange: UserPreviewCacheEntry): void {
    if (previewChange.changed !== null) {
      if (!previewChange.changed) notifyIdentityChanged();
      return;
    }
    void previewChange.promise.then(
      (changed) => {
        if (changed === false) notifyIdentityChanged();
      },
      () => notifyIdentityChanged(),
    );
  }

  function staleIdentityConfirmation(): CurrentUserConfirmation {
    return {
      status: "unconfirmed",
      sessionEpoch: authEpoch.value,
      sessionUserId: currentUserId(),
    };
  }

  function confirmationMatchesCurrentSession(confirmation: CurrentUserConfirmation): boolean {
    if (confirmation.status === "superseded") return false;
    if (
      confirmation.sessionEpoch !== authEpoch.value ||
      confirmation.sessionUserId !== currentUserId()
    ) {
      return false;
    }
    if (confirmation.status === "user") {
      return currentUserId() === String(confirmation.user.id);
    }
    if (confirmation.status === "signed-out") return currentUserId() === "";
    return true;
  }

  function notifySupersededRequestWaiters(newSeq: number): void {
    for (const waiter of supersededRequestWaiters) {
      if (waiter.seq >= newSeq) continue;
      supersededRequestWaiters.delete(waiter);
      waiter.resolve({ status: "superseded", seq: waiter.seq });
    }
  }

  function createSupersededRequestWaiter(seq: number): {
    promise: Promise<CurrentUserConfirmation>;
    cancel: () => void;
  } {
    let waiter!: {
      seq: number;
      resolve: (result: CurrentUserConfirmation) => void;
    };
    const promise = new Promise<CurrentUserConfirmation>((resolve) => {
      waiter = { seq, resolve };
      supersededRequestWaiters.add(waiter);
    });
    return {
      promise,
      cancel: () => supersededRequestWaiters.delete(waiter),
    };
  }

  function rejectInvalidReceipt(): never {
    void confirmCurrentUserIdentity({ followSuperseded: true }).then((confirmation) => {
      if (confirmation.status === "user" || confirmation.status === "signed-out") {
        notifyIdentityChangedAfterPreviewChange(confirmation.previewChange);
      }
    });
    throw new Error("服务器返回异常，请刷新页面确认结果");
  }

  function requestCurrentUserIdentity(
    options: { force?: boolean; supersede?: boolean } = {},
  ): Promise<CurrentUserConfirmation> {
    const { force = false, supersede = false } = options;
    if (!supersede) {
      if (loadCurrentUserHandle) {
        if (loadCurrentUserHandle.epoch === authEpoch.value) return loadCurrentUserHandle.promise;
      } else if (currentUserLoaded && !force) {
        const user = currentUser.value;
        const cached: CurrentUserConfirmation = user
          ? {
              status: "user",
              user,
              previewChange: {
                preview: currentUserPreview.value,
                changed: true,
                promise: Promise.resolve(true),
              },
              sessionEpoch: authEpoch.value,
              sessionUserId: currentUserId(),
            }
          : {
              status: "signed-out",
              previewChange: { preview: null, changed: true, promise: Promise.resolve(true) },
              sessionEpoch: authEpoch.value,
              sessionUserId: currentUserId(),
            };
        return Promise.resolve(cached);
      }
    }
    const epoch = authEpoch.value;
    const seq = ++loadCurrentUserSeq;
    const superseded = (): CurrentUserConfirmation => ({ status: "superseded", seq });
    const remember = (result: CurrentUserConfirmation): CurrentUserConfirmation => {
      lastIdentityConfirmation = { seq, result };
      return result;
    };
    const request = (async (): Promise<CurrentUserConfirmation> => {
      const isCurrent = () => seq === loadCurrentUserSeq && epoch === authEpoch.value;
      try {
        const response = await fetch(`${apiBaseUrl}/v1/me`, { credentials: "include" });
        if (response.status === 401 || response.status === 403) {
          if (!isCurrent()) return superseded();
          const previewChange = clearLocalAuthState();
          return remember({
            status: "signed-out",
            previewChange,
            sessionEpoch: authEpoch.value,
            sessionUserId: currentUserId(),
          });
        }
        if (!response.ok) {
          if (!isCurrent()) return superseded();
          currentUserError.value = `验证登录状态失败（HTTP ${response.status}）`;
          return remember({
            status: "unconfirmed",
            sessionEpoch: authEpoch.value,
            sessionUserId: currentUserId(),
          });
        }
        let data: unknown = null;
        try {
          data = await response.json();
        } catch {
          // 非 JSON 正文按异常回执处理
        }
        if (!isCurrent()) return superseded();
        const user = parseUser(data);
        if (!user) {
          currentUserError.value = "服务器返回异常，请刷新页面确认结果";
          return remember({
            status: "unconfirmed",
            sessionEpoch: authEpoch.value,
            sessionUserId: currentUserId(),
          });
        }
        const previewChange = adoptCurrentUser(user);
        identityConfirmationSeq.value += 1;
        return remember({
          status: "user",
          user,
          previewChange,
          sessionEpoch: authEpoch.value,
          sessionUserId: currentUserId(),
        });
      } catch {
        if (!isCurrent()) return superseded();
        currentUserError.value = "网络异常，暂时无法验证登录状态";
        return remember({
          status: "unconfirmed",
          sessionEpoch: authEpoch.value,
          sessionUserId: currentUserId(),
        });
      }
    })();
    const tracked = (async (): Promise<CurrentUserConfirmation> => {
      try {
        return await request;
      } finally {
        if (loadCurrentUserHandle?.seq === seq) loadCurrentUserHandle = null;
      }
    })();
    loadCurrentUserHandle = { seq, epoch, promise: tracked };
    notifySupersededRequestWaiters(seq);
    return tracked;
  }

  async function loadCurrentUser(options: { force?: boolean } = {}): Promise<void> {
    await requestCurrentUserIdentity(options);
  }

  // 跟随期间最新的请求也可能再次被取代，所以循环等待直到出现最终结果，并用跳数上限防止异常循环。
  async function followSupersededConfirmation(
    supersededSeq: number,
  ): Promise<CurrentUserConfirmation> {
    let followedSeq = supersededSeq;
    for (let hop = 0; hop < MAX_SUPERSEDED_FOLLOW_HOPS; hop += 1) {
      const pending = loadCurrentUserHandle;
      if (!(pending && pending.seq > followedSeq)) {
        const settled = lastIdentityConfirmation;
        const latest = settled && settled.seq > followedSeq ? settled.result : null;
        if (!latest) break;
        return confirmationMatchesCurrentSession(latest) ? latest : staleIdentityConfirmation();
      }
      const waiter = createSupersededRequestWaiter(pending.seq);
      let result: CurrentUserConfirmation;
      try {
        result = await Promise.race([pending.promise, waiter.promise]);
      } finally {
        waiter.cancel();
      }
      if (result.status !== "superseded") {
        return confirmationMatchesCurrentSession(result) ? result : staleIdentityConfirmation();
      }
      followedSeq = result.seq;
    }
    return { status: "superseded", seq: followedSeq };
  }

  async function confirmCurrentUserIdentity(
    options: { followSuperseded?: boolean } = {},
  ): Promise<CurrentUserConfirmation> {
    if (!options.followSuperseded) {
      return requestCurrentUserIdentity({ force: true, supersede: true });
    }
    const firstPromise = requestCurrentUserIdentity({ force: true, supersede: true });
    const firstSeq = loadCurrentUserSeq;
    const waiter = createSupersededRequestWaiter(firstSeq);
    let first: CurrentUserConfirmation;
    try {
      first = await Promise.race([firstPromise, waiter.promise]);
    } finally {
      waiter.cancel();
    }
    if (first.status !== "superseded") {
      return confirmationMatchesCurrentSession(first) ? first : staleIdentityConfirmation();
    }
    return followSupersededConfirmation(first.seq);
  }

  function notifyIdentityChanged(): void {
    try {
      identitySyncChannel?.postMessage(null);
    } catch {
      // A closed or unavailable channel must not block the local identity update.
    }
  }

  async function finishSessionEnd(
    initialUserId: string,
    requestLoginEpoch: number,
  ): Promise<boolean> {
    if (currentUserId() === initialUserId && explicitLoginEpoch === requestLoginEpoch) {
      notifyIdentityChangedAfterPreviewChange(clearLocalAuthState());
      return true;
    }
    const confirmation = await confirmCurrentUserIdentity({ followSuperseded: true });
    if (confirmation.status !== "signed-out") return false;
    notifyIdentityChangedAfterPreviewChange(confirmation.previewChange);
    return true;
  }

  function syncIdentityFromOtherTab(): void {
    authEpoch.value += 1;
    currentUserPreview.value = readCachedUserPreview();
    void loadCurrentUser({ force: true });
  }

  function handleUserPreviewStorageEvent(event: StorageEvent): void {
    if (!isUserPreviewStorageEvent(event)) return;
    syncIdentityFromOtherTab();
  }

  function handleIdentitySyncMessage(): void {
    syncIdentityFromOtherTab();
  }

  if (typeof window !== "undefined") {
    window.addEventListener("storage", handleUserPreviewStorageEvent);
    if (typeof window.BroadcastChannel === "function") {
      try {
        identitySyncChannel = new window.BroadcastChannel(AUTH_SYNC_CHANNEL_NAME);
        identitySyncChannel.onmessage = handleIdentitySyncMessage;
      } catch {
        identitySyncChannel = null;
      }
    }
    onScopeDispose(() => {
      window.removeEventListener("storage", handleUserPreviewStorageEvent);
      if (identitySyncChannel) {
        identitySyncChannel.onmessage = null;
        identitySyncChannel.close();
        identitySyncChannel = null;
      }
    });
  }
  function loginWithOAuth(
    provider: OAuthProviderKey,
    destination?: unknown,
    options?: { trustDevice?: boolean },
  ): void {
    const params = new URLSearchParams();
    if (typeof destination === "string" && destination) {
      params.set("next", destination);
    }
    if (options?.trustDevice) {
      params.set("trust_device", "1");
    }
    const query = params.toString() ? `?${params.toString()}` : "";
    if (provider === "github") {
      window.location.href = `${apiBaseUrl}/v1/auth/github/login${query}`;
      return;
    }
    window.location.href = `${apiBaseUrl}/v1/auth/oauth/${encodeURIComponent(provider)}/login${query}`;
  }

  function loginWithGithub(destination?: unknown, options?: { trustDevice?: boolean }): void {
    loginWithOAuth("github", destination, options);
  }

  async function loginWithPassword(payload: {
    username: string;
    password: string;
    trust_device?: boolean;
  }): Promise<User> {
    return withAuthSessionLock(async () => {
      const epoch = authEpoch.value;
      const response = await fetch(`${apiBaseUrl}/v1/auth/internal/login`, {
        method: "POST",
        credentials: "include",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorMessage(data, "登录失败"));
      return applyAuthenticatedUser(data, epoch);
    });
  }

  async function applyAuthenticatedUser(payload: unknown, epoch: number): Promise<User> {
    const receipt = parseLoginResponse(payload);
    if (!receipt) rejectInvalidReceipt();
    const changedDuringLogin = epoch !== authEpoch.value;
    authEpoch.value += 1;
    explicitLoginEpoch += 1;
    if (!changedDuringLogin) {
      const previewChange = adoptCurrentUser(receipt.user);
      identityConfirmationSeq.value += 1;
      notifyIdentityChangedAfterPreviewChange(previewChange);
      return receipt.user;
    }
    const confirmed = await confirmCurrentUserIdentity({ followSuperseded: true });
    if (
      confirmed.status !== "user" ||
      String(confirmed.user.id) !== String(receipt.user.id) ||
      !confirmationMatchesCurrentSession(confirmed)
    ) {
      const message =
        confirmed.status === "unconfirmed" && currentUserError.value
          ? currentUserError.value
          : "登录状态已变化，请重新登录";
      throw new Error(message);
    }
    notifyIdentityChangedAfterPreviewChange(confirmed.previewChange);
    return confirmed.user;
  }

  async function registerWithEmailDirect(payload: {
    username: string;
    email: string;
    password: string;
    trust_device?: boolean;
  }): Promise<User> {
    return withAuthSessionLock(async () => {
      const epoch = authEpoch.value;
      const response = await fetch(`${apiBaseUrl}/v1/auth/email/register`, {
        method: "POST",
        credentials: "include",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok)
        throw Object.assign(new Error(apiErrorMessage(data, "注册失败")), { code: data.code });
      return applyAuthenticatedUser(data, epoch);
    });
  }

  async function requestEmailRegisterCode(payload: {
    username: string;
    email: string;
    password: string;
  }) {
    const response = await fetch(`${apiBaseUrl}/v1/auth/email/register/request`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "发送验证码失败")), { code: data?.code });
    const message = "注册验证码发送结果无法确认";
    return requireMarketResponse(emailRegisterCodeResponseSchema, data, message);
  }

  async function verifyEmailRegisterCode(payload: {
    registration_id: string;
    code: string;
    trust_device?: boolean;
  }): Promise<User> {
    return withAuthSessionLock(async () => {
      const epoch = authEpoch.value;
      const response = await fetch(`${apiBaseUrl}/v1/auth/email/register/verify`, {
        method: "POST",
        credentials: "include",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok)
        throw Object.assign(new Error(apiErrorMessage(data, "验证码校验失败")), {
          code: data.code,
        });
      return applyAuthenticatedUser(data, epoch);
    });
  }

  async function requestPasswordResetCode(payload: { email: string }) {
    const response = await fetch(`${apiBaseUrl}/v1/auth/email/password-reset/request`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "发送重置验证码失败")), {
        code: data?.code,
      });
    const message = "重置验证码发送结果无法确认";
    return requireMarketResponse(passwordResetCodeResponseSchema, data, message);
  }

  async function verifyPasswordResetCode(payload: {
    reset_id: string;
    code: string;
    new_password: string;
  }): Promise<{ reset: true }> {
    const response = await fetch(`${apiBaseUrl}/v1/auth/email/password-reset/verify`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "密码重置失败")), { code: data.code });
    const receipt = parsePasswordResetVerifyResponse(data);
    if (!receipt) rejectInvalidReceipt();
    return receipt;
  }

  async function updateMyPassword(payload: {
    current_password?: string;
    new_password: string;
    email?: string;
  }): Promise<User> {
    const epoch = authEpoch.value;
    const response = await fetch(`${apiBaseUrl}/v1/me/password`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "更新密码失败")), { code: data.code });
    const receipt = parsePasswordChangeResponse(data);
    if (!receipt) rejectInvalidReceipt();
    if (epoch === authEpoch.value) void adoptCurrentUser(receipt.user);
    return receipt.user;
  }

  async function requestEmailChange(payload: {
    current_password: string;
    new_email: string;
  }): Promise<EmailChangeRequestResult> {
    const epoch = authEpoch.value;
    const response = await fetch(`${apiBaseUrl}/v1/me/email/change/request`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "修改邮箱失败")), { code: data.code });
    const receipt = parseEmailChangeRequestResponse(data);
    if (!receipt) rejectInvalidReceipt();
    if (receipt.completed && epoch === authEpoch.value) void adoptCurrentUser(receipt.user);
    return receipt;
  }

  async function verifyEmailChange(payload: { change_id: string; code: string }): Promise<User> {
    const epoch = authEpoch.value;
    const response = await fetch(`${apiBaseUrl}/v1/me/email/change/verify`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "验证新邮箱失败")), { code: data.code });
    const receipt = parseEmailChangeVerifyResponse(data);
    if (!receipt) rejectInvalidReceipt();
    if (epoch === authEpoch.value) void adoptCurrentUser(receipt.user);
    return receipt.user;
  }

  async function loadMyOAuthIdentities(): Promise<OAuthIdentity[]> {
    const response = await fetch(`${apiBaseUrl}/v1/me/oauth-identities`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "加载 OAuth 绑定失败"));
    const receipt = parseOAuthIdentitiesResponse(data);
    if (!receipt) rejectInvalidReceipt();
    return receipt.items;
  }

  async function unbindMyOAuthIdentity(identityId: string): Promise<User> {
    const epoch = authEpoch.value;
    const response = await fetch(
      `${apiBaseUrl}/v1/me/oauth-identities/${encodeURIComponent(identityId)}`,
      {
        method: "DELETE",
        credentials: "include",
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "解绑 OAuth 失败")), { code: data.code });
    const receipt = parseUnbindOAuthResponse(data);
    if (!receipt) rejectInvalidReceipt();
    if (epoch === authEpoch.value) void adoptCurrentUser(receipt.user);
    return receipt.user;
  }

  function clearLocalAuthState(): UserPreviewCacheEntry {
    currentUser.value = null;
    currentUserPreview.value = null;
    currentUserError.value = "";
    currentUserLoaded = true;
    authEpoch.value += 1;
    identityConfirmationSeq.value += 1;
    return clearUserPreviewEntry();
  }

  async function loadMySessions(): Promise<UserSession[]> {
    const response = await fetch(`${apiBaseUrl}/v1/me/sessions`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "加载登录设备失败"));
    const receipt = parseSessionListResponse(data);
    if (!receipt) rejectInvalidReceipt();
    return receipt.items;
  }

  async function revokeMySession(
    sessionId: string,
  ): Promise<{ revoked: boolean; is_current: boolean } | null> {
    const initialUserId = currentUserId();
    return withAuthSessionLock(
      async () => {
        if (currentUserId() !== initialUserId) return null;
        const requestLoginEpoch = explicitLoginEpoch;
        const response = await fetch(
          `${apiBaseUrl}/v1/me/sessions/${encodeURIComponent(sessionId)}`,
          {
            method: "DELETE",
            credentials: "include",
          },
        );
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(apiErrorMessage(data, "下线设备失败"));
        const receipt = parseSessionRevokeResponse(data);
        if (!receipt) rejectInvalidReceipt();
        if (!receipt.is_current) return currentUserId() === initialUserId ? receipt : null;
        return (await finishSessionEnd(initialUserId, requestLoginEpoch)) ? receipt : null;
      },
      { ifAvailable: true },
    );
  }

  async function revokeOtherSessions(): Promise<{ revoked_count: number } | null> {
    const initialUserId = currentUserId();
    return withAuthSessionLock(async () => {
      if (!initialUserId || currentUserId() !== initialUserId) return null;
      const confirmed = await confirmCurrentUserIdentity({ followSuperseded: true });
      if (confirmed.status === "signed-out") return null;
      if (currentUserId() !== initialUserId) return null;
      if (confirmed.status !== "user") {
        throw new Error(currentUserError.value || "验证登录状态失败，请稍后重试");
      }
      const response = await fetch(`${apiBaseUrl}/v1/me/sessions/revoke-others`, {
        method: "POST",
        credentials: "include",
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorMessage(data, "注销其他设备失败"));
      const receipt = parseRevokeOthersResponse(data);
      if (!receipt) rejectInvalidReceipt();
      if (currentUserId() !== initialUserId) return null;
      return receipt;
    });
  }

  async function logout(options: { waitForLock?: boolean } = {}): Promise<void | false> {
    const initialUserId = currentUserId();
    return withAuthSessionLock(
      async () => {
        if (currentUserId() !== initialUserId) return false;
        // 等待锁期间其他标签页可能已换号而本页尚未刷新，所以获锁后先向服务端核对当前身份。
        if (options.waitForLock) {
          const confirmed = await confirmCurrentUserIdentity({ followSuperseded: true });
          if (confirmed.status === "signed-out") return false;
          if (currentUserId() !== initialUserId) return false;
          if (confirmed.status !== "user") {
            throw new Error(currentUserError.value || "验证登录状态失败，请稍后重试");
          }
        }
        const requestLoginEpoch = explicitLoginEpoch;
        const response = await fetch(`${apiBaseUrl}/v1/auth/logout`, {
          method: "POST",
          credentials: "include",
        });
        if (!response.ok) {
          const data = await response.json().catch(() => ({}));
          throw new Error(apiErrorMessage(data, "退出失败"));
        }
        return (await finishSessionEnd(initialUserId, requestLoginEpoch)) ? undefined : false;
      },
      { ifAvailable: !options.waitForLock },
    );
  }

  async function updateProfile(payload: Partial<User> & Record<string, unknown>): Promise<User> {
    const epoch = authEpoch.value;
    const response = await fetch(`${apiBaseUrl}/v1/me/profile`, {
      method: "PATCH",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || data.error || "更新失败");
    const parsed = parseUser(data);
    if (!parsed) rejectInvalidReceipt();
    if (epoch === authEpoch.value) void adoptCurrentUser(parsed);
    return parsed;
  }

  return {
    authEpoch: computed(() => authEpoch.value),
    identityConfirmationSeq: computed(() => identityConfirmationSeq.value),
    currentUser,
    currentUserPreview,
    currentUserError,
    loadCurrentUser,
    loginWithGithub,
    loginWithOAuth,
    loginWithPassword,
    registerWithEmailDirect,
    requestEmailRegisterCode,
    verifyEmailRegisterCode,
    requestPasswordResetCode,
    verifyPasswordResetCode,
    updateMyPassword,
    requestEmailChange,
    verifyEmailChange,
    loadMyOAuthIdentities,
    unbindMyOAuthIdentity,
    loadMySessions,
    revokeMySession,
    revokeOtherSessions,
    logout,
    updateProfile,
    uploadMyAvatar,
    deleteMyAvatar,
  };
});

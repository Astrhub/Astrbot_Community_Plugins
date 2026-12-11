import { useMessage } from "naive-ui";
import { useRoute, useRouter } from "vue-router";

export function useGithubAppCallback() {
  const route = useRoute();
  const router = useRouter();
  const message = useMessage();

  async function handleGithubAppCallback(onConnected?: () => void | Promise<void>): Promise<void> {
    const raw = route.query.github_app_status;
    const status = Array.isArray(raw) ? raw[0] : raw;
    if (status !== "connected" && status !== "pending_approval") return;

    if (status === "connected") {
      message.success("GitHub App 安装授权已连接");
      await onConnected?.();
    } else {
      message.info("GitHub App 安装申请已提交，待组织管理员审批通过后生效");
    }

    const query = { ...route.query };
    delete query.github_app_status;
    await router.replace({ query });
  }

  return { handleGithubAppCallback };
}

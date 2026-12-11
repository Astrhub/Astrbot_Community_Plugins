<script setup lang="ts">
import { computed, onBeforeUnmount, shallowRef, useTemplateRef } from 'vue'

const {
  url = 'https://plugins.eloina.cn/plugins.json',
  heading = '官方社区插件源',
  badge = 'AstrBot 插件源',
} = defineProps<{
  url?: string
  heading?: string
  badge?: string
}>()

const status = shallowRef<'idle' | 'copied' | 'failed'>('idle')
const codeRef = useTemplateRef<HTMLElement>('codeEl')
let resetTimer: ReturnType<typeof setTimeout> | null = null

const buttonLabel = computed(() => {
  if (status.value === 'copied') return '已复制'
  if (status.value === 'failed') return '请手动复制'
  return '复制地址'
})

const buttonClasses = computed(() => ({
  'source-copy-btn': true,
  'is-copied': status.value === 'copied',
  'is-failed': status.value === 'failed',
}))

function clearResetTimer() {
  if (resetTimer !== null) {
    clearTimeout(resetTimer)
    resetTimer = null
  }
}

function scheduleReset() {
  clearResetTimer()
  resetTimer = setTimeout(() => {
    status.value = 'idle'
    resetTimer = null
  }, 2000)
}

function selectSourceUrl() {
  const element = codeRef.value
  if (!element || typeof window === 'undefined') return
  const selection = window.getSelection()
  if (!selection) return
  const range = document.createRange()
  range.selectNodeContents(element)
  selection.removeAllRanges()
  selection.addRange(range)
}

function copyViaTextarea(text: string): boolean {
  if (typeof document === 'undefined') return false
  const textarea = document.createElement('textarea')
  textarea.value = text
  textarea.setAttribute('readonly', '')
  textarea.style.position = 'fixed'
  textarea.style.top = '-9999px'
  textarea.style.left = '-9999px'
  document.body.appendChild(textarea)
  textarea.select()
  let copied = false
  try {
    copied = document.execCommand('copy')
  } catch {
    copied = false
  }
  document.body.removeChild(textarea)
  return copied
}

async function handleCopy() {
  let copied = false
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(url)
      copied = true
    } catch {
      copied = copyViaTextarea(url)
    }
  } else {
    copied = copyViaTextarea(url)
  }

  if (copied) {
    status.value = 'copied'
  } else {
    status.value = 'failed'
    selectSourceUrl()
  }
  scheduleReset()
}

onBeforeUnmount(() => {
  clearResetTimer()
})
</script>

<template>
  <aside class="source-card" aria-labelledby="source-card-heading">
    <div class="source-card-header">
      <h2 id="source-card-heading" class="source-card-title">{{ heading }}</h2>
      <span class="source-card-badge">{{ badge }}</span>
    </div>

    <div class="source-url-box">
      <code ref="codeEl" class="source-url-text" tabindex="0" @click="selectSourceUrl">{{ url }}</code>
      <button
        type="button"
        :class="buttonClasses"
        :aria-label="`复制插件源地址 ${url}`"
        @click="handleCopy"
      >
        <svg
          v-if="status === 'copied'"
          class="source-copy-icon"
          viewBox="0 0 16 16"
          fill="none"
          aria-hidden="true"
        >
          <path
            d="M3.5 8.5L6.5 11.5L12.5 4.5"
            stroke="currentColor"
            stroke-width="1.6"
            stroke-linecap="round"
            stroke-linejoin="round"
          />
        </svg>
        <svg
          v-else
          class="source-copy-icon"
          viewBox="0 0 16 16"
          fill="none"
          aria-hidden="true"
        >
          <rect
            x="5.5"
            y="5.5"
            width="8"
            height="8"
            rx="1.5"
            stroke="currentColor"
            stroke-width="1.5"
          />
          <path
            d="M10.5 5.5V4C10.5 3.17157 9.82843 2.5 9 2.5H4C3.17157 2.5 2.5 3.17157 2.5 4V9C2.5 9.82843 3.17157 10.5 4 10.5H5.5"
            stroke="currentColor"
            stroke-width="1.5"
            stroke-linecap="round"
          />
        </svg>
        <span>{{ buttonLabel }}</span>
      </button>
    </div>

    <ol class="source-steps">
      <li>点击「复制地址」按钮复制插件源地址</li>
      <li>打开 AstrBot 面板，进入「插件 → 插件市场 → 插件源管理」</li>
      <li>添加并切换到该源，即可搜索并安装社区插件</li>
    </ol>

    <div class="source-card-footer">
      <a class="source-card-link" href="./guide/install.html">
        <span>查看详细配置步骤</span>
        <span aria-hidden="true">→</span>
      </a>
    </div>
  </aside>
</template>

<style scoped>
.source-card {
  min-width: 0;
  padding: 22px;
  border: 1px solid var(--border-base);
  border-radius: var(--card-radius);
  background: var(--bg-card);
  box-shadow: var(--shadow-sm);
}

.source-card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 14px;
}

.source-card-title {
  margin: 0;
  color: var(--text-primary);
  font-size: 16px;
  font-weight: 650;
  line-height: 1.4;
}

.source-card-badge {
  flex-shrink: 0;
  padding: 3px 9px;
  border-radius: 999px;
  background: var(--primary-light);
  color: var(--text-tag);
  font-size: 12px;
  font-weight: 600;
  line-height: 1.4;
}

.source-url-box {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 8px 8px 12px;
  border: 1px solid var(--border-base);
  border-radius: var(--card-inner-radius);
  background: var(--bg-hover);
}

.source-url-text {
  min-width: 0;
  flex: 1;
  color: var(--text-primary);
  font-family: var(--font-family-mono);
  font-size: 12.5px;
  line-height: 1.5;
  white-space: nowrap;
  overflow-x: auto;
  scrollbar-width: none;
  background: transparent;
  cursor: text;
}

.source-url-text::-webkit-scrollbar {
  display: none;
}

.source-url-text:focus-visible {
  outline: 2px solid var(--primary-color);
  outline-offset: 2px;
  border-radius: 4px;
}

.source-copy-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  flex-shrink: 0;
  min-height: 34px;
  padding: 6px 12px;
  border: 1px solid var(--border-base);
  border-radius: 6px;
  background: var(--bg-card);
  color: var(--text-primary);
  font-size: 13px;
  font-weight: 600;
  line-height: 1;
  cursor: pointer;
  transition:
    border-color 0.15s ease,
    background-color 0.15s ease,
    color 0.15s ease;
}

.source-copy-btn:hover,
.source-copy-btn:focus-visible {
  border-color: var(--primary-color);
  color: var(--primary-color);
  outline: none;
}

.source-copy-btn.is-copied {
  border-color: var(--success-color);
  color: var(--success-color);
}

.source-copy-btn.is-failed {
  border-color: var(--error-color);
  color: var(--error-color);
}

.source-copy-icon {
  width: 14px;
  height: 14px;
  flex-shrink: 0;
}

.source-steps {
  margin: 16px 0 0;
  padding-left: 18px;
  list-style: decimal;
  color: var(--text-secondary);
  font-size: 13.5px;
  line-height: 1.7;
}

.source-steps li + li {
  margin-top: 4px;
}

.source-card-footer {
  margin-top: 16px;
  padding-top: 12px;
  border-top: 1px solid var(--border-base);
}

.source-card-link {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--primary-color);
  font-size: 13.5px;
  font-weight: 600;
  text-decoration: none;
}

.source-card-link:hover,
.source-card-link:focus-visible {
  color: var(--primary-hover);
  text-decoration: underline;
  outline: none;
}

@media (max-width: 540px) {
  .source-card {
    padding: 16px;
  }

  .source-url-box {
    flex-direction: column;
    align-items: stretch;
    padding: 10px;
  }

  .source-copy-btn {
    width: 100%;
    min-height: 38px;
  }
}
</style>

<script setup lang="ts">
import { computed, onBeforeUnmount, shallowRef, useTemplateRef } from 'vue'
import HandbookIcon from './HandbookIcon.vue'

const {
  url = 'https://plugins.eloina.cn/plugins.json',
  heading = '官方社区插件源',
  badge = 'JSON 源',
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
  if (status.value === 'failed') return '手动复制'
  return '复制'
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
      <div class="source-card-title-group">
        <span class="source-card-icon" aria-hidden="true">
          <HandbookIcon name="link" :size="14" />
        </span>
        <h2 id="source-card-heading" class="source-card-title">{{ heading }}</h2>
      </div>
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
        <HandbookIcon :name="status === 'copied' ? 'check' : 'copy'" :size="13" />
        <span>{{ buttonLabel }}</span>
      </button>
    </div>

    <ol class="source-steps">
      <li><span class="step-num" aria-hidden="true">1</span><span>复制上方地址</span></li>
      <li>
        <span class="step-num" aria-hidden="true">2</span>
        <span>在 AstrBot 面板进入「插件 → 插件市场 → 插件源管理」</span>
      </li>
      <li><span class="step-num" aria-hidden="true">3</span><span>添加并切换该源即可搜索安装</span></li>
    </ol>

    <div class="source-card-footer">
      <a class="source-card-link" href="./guide/install.html">
        <span>查看详细配置步骤</span>
        <HandbookIcon name="arrow-right" :size="13" class="source-link-arrow" />
      </a>
    </div>
  </aside>
</template>

<style scoped>
.source-card {
  min-width: 0;
  padding: 16px 18px;
  border: 1px solid var(--border-base);
  border-radius: 10px;
  background: var(--bg-card);
  box-shadow: var(--shadow-sm);
}

.source-card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
}

.source-card-title-group {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.source-card-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border-radius: 6px;
  background: var(--primary-light);
  color: var(--primary-color);
  flex-shrink: 0;
}

.source-card-title {
  margin: 0;
  color: var(--text-primary);
  font-size: 14px;
  font-weight: 600;
  line-height: 1.35;
}

.source-card-badge {
  flex-shrink: 0;
  padding: 2px 8px;
  border: 1px solid color-mix(in srgb, var(--primary-color) 22%, transparent);
  border-radius: 999px;
  background: var(--primary-light);
  color: var(--text-tag);
  font-size: 11.5px;
  font-weight: 550;
  line-height: 1.35;
}

.source-url-box {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 5px 5px 5px 11px;
  border: 1px solid var(--border-base);
  border-radius: 8px;
  background: var(--bg-hover);
  transition: border-color 0.15s ease;
}

.source-url-box:focus-within {
  border-color: var(--primary-color);
}

.source-url-text {
  min-width: 0;
  flex: 1;
  color: var(--text-primary);
  font-family: var(--font-family-mono);
  font-size: 12px;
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
  outline: none;
}

.source-copy-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  flex-shrink: 0;
  height: 28px;
  padding: 0 10px;
  border: 1px solid var(--border-base);
  border-radius: 6px;
  background: var(--bg-card);
  color: var(--text-primary);
  font-size: 12px;
  font-weight: 550;
  line-height: 1;
  cursor: pointer;
  box-shadow: 0 1px 1px rgba(15, 23, 42, 0.04);
  transition:
    border-color 0.15s ease,
    background-color 0.15s ease,
    color 0.15s ease;
}

.source-copy-btn:hover,
.source-copy-btn:focus-visible {
  border-color: var(--primary-color);
  color: var(--primary-color);
  background: var(--bg-card);
  outline: none;
}

.source-copy-btn.is-copied {
  border-color: color-mix(in srgb, var(--success-color) 45%, transparent);
  background: color-mix(in srgb, var(--success-color) 10%, var(--bg-card));
  color: var(--success-color);
}

.source-copy-btn.is-failed {
  border-color: color-mix(in srgb, var(--error-color) 45%, transparent);
  background: color-mix(in srgb, var(--error-color) 10%, var(--bg-card));
  color: var(--error-color);
}

.source-steps {
  display: flex;
  flex-direction: column;
  gap: 7px;
  margin: 13px 0 0;
  padding: 0;
  list-style: none;
  color: var(--text-secondary);
  font-size: 12.5px;
  line-height: 1.55;
}

.source-steps li {
  display: flex;
  align-items: baseline;
  gap: 8px;
}

.step-num {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 17px;
  height: 17px;
  border-radius: 999px;
  background: var(--bg-hover);
  border: 1px solid var(--border-base);
  color: var(--text-tertiary);
  font-size: 10.5px;
  font-weight: 600;
  flex-shrink: 0;
}

.source-card-footer {
  margin-top: 13px;
  padding-top: 10px;
  border-top: 1px solid var(--border-base);
}

.source-card-link {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--primary-color);
  font-size: 12.5px;
  font-weight: 550;
  text-decoration: none;
}

.source-link-arrow {
  transition: transform 0.15s ease;
}

.source-card-link:hover,
.source-card-link:focus-visible {
  color: var(--primary-hover);
  outline: none;
}

.source-card-link:hover .source-link-arrow,
.source-card-link:focus-visible .source-link-arrow {
  transform: translateX(2px);
}

@media (max-width: 540px) {
  .source-card {
    padding: 14px;
  }

  .source-url-box {
    flex-direction: column;
    align-items: stretch;
    padding: 8px;
  }

  .source-copy-btn {
    width: 100%;
    height: 32px;
  }
}
</style>

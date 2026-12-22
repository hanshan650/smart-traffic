import { getCurrentInstance, onBeforeUnmount, ref } from 'vue'

export type NoticeTone = 'ok' | 'warn' | 'danger'

/**
 * 轻量提示气泡管理。
 *
 * 自动处理定时器去重与组件卸载清理，避免各页面重复写 `toast` / `toastTimer`。
 */
export function useToast(defaultDuration = 2600) {
  const toast = ref('')
  let timer: ReturnType<typeof setTimeout> | null = null

  function clearToast(): void {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
    toast.value = ''
  }

  function showToast(message: string, durationMs = defaultDuration): void {
    clearToast()
    toast.value = message
    if (durationMs > 0) {
      timer = setTimeout(() => {
        timer = null
        toast.value = ''
      }, durationMs)
    }
  }

  if (getCurrentInstance()) {
    onBeforeUnmount(clearToast)
  }

  return { toast, showToast, clearToast }
}

/**
 * 带语义等级（ok / warn / danger）的状态提示消息管理。
 */
export function useNotice(defaultDuration = 4000) {
  const message = ref('')
  const tone = ref<NoticeTone>('ok')
  let timer: ReturnType<typeof setTimeout> | null = null

  function clearNotice(): void {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
    message.value = ''
  }

  function notify(text: string, nextTone: NoticeTone = 'ok', durationMs = defaultDuration): void {
    clearNotice()
    message.value = text
    tone.value = nextTone
    if (durationMs > 0) {
      timer = setTimeout(() => {
        timer = null
        message.value = ''
      }, durationMs)
    }
  }

  if (getCurrentInstance()) {
    onBeforeUnmount(clearNotice)
  }

  return { message, tone, notify, clearNotice }
}

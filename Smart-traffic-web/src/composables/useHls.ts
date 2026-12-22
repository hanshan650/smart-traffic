/**
 * HLS 播放器托管
 * ==============
 * 单路 HLS 的挂载 / 重挂 / 销毁与状态机。
 *
 * 抽成 composable 的原因：监控瓦片与放大视图都要播同一路流，
 * 若各写一遍，Hls.js 的实例生命周期（尤其是 ``destroy`` 时机）
 * 很容易在其中一处漏掉，导致内存与网络连接泄漏。
 */
import Hls from 'hls.js'
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { Ref } from 'vue'

export type HlsStatus = 'loading' | 'playing' | 'error'

const HLS_PATTERN = /\.m3u8(\?|#|$)/i

export function useHls(videoEl: Ref<HTMLVideoElement | null>, url: Ref<string>) {
  const status = ref<HlsStatus>('loading')
  let hls: Hls | null = null
  let attachSeq = 0
  let metadataTarget: HTMLVideoElement | null = null
  let metadataHandler: (() => void) | null = null

  function clearMetadataListener(): void {
    if (metadataTarget && metadataHandler) {
      metadataTarget.removeEventListener('loadedmetadata', metadataHandler)
    }
    metadataTarget = null
    metadataHandler = null
  }

  function destroy(): void {
    attachSeq += 1
    clearMetadataListener()
    if (hls) {
      hls.destroy()
      hls = null
    }
    const video = videoEl.value
    if (video) {
      video.removeAttribute('src')
      video.load()
    }
  }

  /**
   * 挂载播放器。
   *
   * ``maxBufferLength`` 压得较小是刻意的：监控墙同时播多路，
   * 缓冲过大会让延迟持续累积，反而看不到"实时"画面。
   */
  function attach(target: string): void {
    destroy()
    const seq = ++attachSeq

    const video = videoEl.value
    if (!video || !target) {
      status.value = 'error'
      return
    }

    status.value = 'loading'

    // 非 HLS 地址（离线视频源返回的 mp4 直链）必须走浏览器原生播放：
    // Hls.js 只吃 m3u8，硬塞 mp4 会直接 fatal error。
    if (!HLS_PATTERN.test(target)) {
      video.loop = true
      video.src = target
      // 各瓦片随机起点：否则同一段素材在多路画面里完全同步，
      // 一眼就能看出是"同一段录像"，失去监控墙的真实感。
      const onLoadedMetadata = () => {
        if (seq !== attachSeq) return
        const { duration } = video
        if (Number.isFinite(duration) && duration > 4) {
          video.currentTime = Math.random() * duration * 0.7
        }
      }
      metadataTarget = video
      metadataHandler = onLoadedMetadata
      video.addEventListener('loadedmetadata', onLoadedMetadata, { once: true })
      void video
        .play()
        .then(() => {
          if (seq === attachSeq) status.value = 'playing'
        })
        .catch(() => {
          if (seq === attachSeq) status.value = 'error'
        })
      return
    }

    video.loop = false

    if (Hls.isSupported()) {
      hls = new Hls({ maxBufferLength: 5, enableWorker: false, lowLatencyMode: true })
      hls.loadSource(target)
      hls.attachMedia(video)
      hls.on(Hls.Events.MANIFEST_PARSED, () => {
        if (seq !== attachSeq) return
        void video.play().catch(() => undefined)
        status.value = 'playing'
      })
      hls.on(Hls.Events.ERROR, (_event, data) => {
        if (seq === attachSeq && data.fatal) status.value = 'error'
      })
    } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
      video.src = target
      void video.play().catch(() => undefined)
      status.value = 'playing'
    } else {
      status.value = 'error'
    }
  }

  onMounted(() => attach(url.value))
  watch(url, (next) => attach(next))
  onBeforeUnmount(destroy)

  return { status, attach, destroy }
}

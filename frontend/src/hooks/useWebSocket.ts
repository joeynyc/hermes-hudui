import { useEffect, useRef, useCallback, useState } from 'react'
import { mutate } from 'swr'
import { answeredAt, restartRequests } from './useApi'

interface WebSocketMessage {
  type: 'data_changed' | 'cache_invalidate' | 'connected' | 'disconnected'
  data_types?: string[]
  data_type?: string
  keys?: string[]
  paths?: string[]
}

type WebSocketStatus = 'connecting' | 'connected' | 'disconnected' | 'error'

interface UseWebSocketReturn {
  status: WebSocketStatus
  lastMessage: WebSocketMessage | null
  sendMessage: (data: string) => void
}

const WS_URL = `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}/ws`
const HEALTH_DEBOUNCE_MS = 750
const HEALTH_MIN_REFRESH_MS = 3000

// A connection can die without the browser noticing for minutes, for example while
// a laptop sleeps. So ask the server for a sign of life now and then, and at once
// when the computer wakes, the network changes or the page is shown again.
const TICK_MS = 1000
const HEARTBEAT_MS = 10_000
const ANSWER_TIMEOUT_MS = 10_000
const URGENT_TIMEOUT_MS = 2000 // longer on a slow connection
const CONNECT_TIMEOUT_MS = 3000
const RESTART_AFTER_MS = 2000
const SLEPT_MS = 5000 // no tick for this long
const MISSED_POLL_MS = 30_000
const MAX_RETRY_MS = 3000
// Also bounds how long a chat's page can seem gone, see _ABANDON_GRACE_S in api/chat.py
const MAX_HIDDEN_RETRY_MS = 30_000

// Paths that changed while the page was hidden, refetched once when it is shown.
const missedPaths = new Set<string>()

// Refetch matching keys now if mounted, otherwise on their next mount, or
// remember the path while the page is hidden. Call `mutate` with the filter
// only: passing `undefined` as data clears the cache.
function revalidatePath(path: string) {
  if (document.visibilityState === 'hidden') {
    missedPaths.add(path)
    return
  }
  mutate((key) => typeof key === 'string' && key.startsWith(path))
}

function catchUp() {
  if (document.visibilityState === 'hidden') return
  const paths = [...missedPaths]
  missedPaths.clear()
  mutate((key) => typeof key === 'string' && paths.some((path) => key.startsWith(path)))
}

export function useWebSocket(): UseWebSocketReturn {
  const [status, setStatus] = useState<WebSocketStatus>('disconnected')
  const [lastMessage, setLastMessage] = useState<WebSocketMessage | null>(null)
  const wsRef = useRef<WebSocket | null>(null)
  const reconnectTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const reconnectAttemptsRef = useRef(0)
  const silenceTimeoutRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const loseRef = useRef<() => void>(() => {})
  const pingSentAtRef = useRef(0)
  const roundTripRef = useRef(0)
  // Refetch everything on screen as soon as the server is heard again
  const outdatedRef = useRef(false)
  const healthRefreshTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const lastHealthRefreshRef = useRef(0)
  // Reconnect calls back into `connect`; going through a ref keeps the callback
  // from referencing its own binding before it is declared.
  const connectRef = useRef<() => void>(() => {})

  const revalidateHealth = useCallback(() => {
    const now = Date.now()
    const elapsed = now - lastHealthRefreshRef.current
    const delay = elapsed >= HEALTH_MIN_REFRESH_MS
      ? HEALTH_DEBOUNCE_MS
      : HEALTH_MIN_REFRESH_MS - elapsed

    if (healthRefreshTimeoutRef.current) {
      clearTimeout(healthRefreshTimeoutRef.current)
    }

    if (document.visibilityState === 'hidden') {
      revalidatePath('/api/health')
      return
    }

    healthRefreshTimeoutRef.current = setTimeout(() => {
      lastHealthRefreshRef.current = Date.now()
      revalidatePath('/api/health')
    }, delay)
  }, [])

  const connect = useCallback(() => {
    if (wsRef.current) return
    if (reconnectTimeoutRef.current) clearTimeout(reconnectTimeoutRef.current)

    setStatus('connecting')

    const ws = new WebSocket(WS_URL)
    wsRef.current = ws

    const heard = () => {
      clearTimeout(silenceTimeoutRef.current)
      silenceTimeoutRef.current = undefined
      if (!outdatedRef.current) return
      outdatedRef.current = false
      missedPaths.add('/api')
      catchUp()
    }

    // Closed, refused or silent: give up on this socket and try a new one
    const lose = () => {
      if (wsRef.current !== ws) return
      wsRef.current = null
      ws.close()
      clearTimeout(silenceTimeoutRef.current)
      silenceTimeoutRef.current = undefined
      setStatus('disconnected')
      // Changes made while the socket is down are never announced.
      outdatedRef.current = true

      // Exponential backoff reconnect
      const longest = document.visibilityState === 'hidden' ? MAX_HIDDEN_RETRY_MS : MAX_RETRY_MS
      const delay = Math.min(1000 * Math.pow(2, reconnectAttemptsRef.current), longest)
      reconnectAttemptsRef.current++

      reconnectTimeoutRef.current = setTimeout(() => {
        connectRef.current()
      }, delay)
    }
    loseRef.current = lose
    pingSentAtRef.current = Date.now()
    // Shorter if the server is known to be close, but longer with each attempt: the
    // connection may have become slow meanwhile.
    const patience = roundTripRef.current
      ? Math.max(CONNECT_TIMEOUT_MS, 6 * roundTripRef.current) + 1000 * reconnectAttemptsRef.current
      : ANSWER_TIMEOUT_MS
    silenceTimeoutRef.current = setTimeout(lose, Math.min(patience, ANSWER_TIMEOUT_MS))

    ws.onopen = () => {
      if (wsRef.current !== ws) return
      setStatus('connected')
      if (outdatedRef.current) {
        restartRequests()
        // The browser may reuse a data connection that died as well. Giving up on the
        // request closes it. Only twice, as the server can also just be slow.
        const openedAt = Date.now()
        for (const wait of [RESTART_AFTER_MS, 3 * RESTART_AFTER_MS]) {
          setTimeout(() => {
            if (wsRef.current === ws && answeredAt < openedAt) restartRequests()
          }, Math.max(wait, 3 * roundTripRef.current))
        }
      }
      heard()
      reconnectAttemptsRef.current = 0
    }

    ws.onmessage = (event) => {
      if (wsRef.current !== ws) return
      heard()
      try {
        // Handle plain text messages (like "pong") - skip them
        if (!event.data.startsWith('{')) {
          roundTripRef.current = Math.max(1, Date.now() - pingSentAtRef.current)
          return
        }
        const data: WebSocketMessage = JSON.parse(event.data)
        setLastMessage(data)

        // Handle data change notifications
        if (data.type === 'data_changed') {
          const changedTypes = data.data_types || (data.data_type ? [data.data_type] : [])
          if (!changedTypes.length) return

          // Map data types to API paths and trigger SWR revalidation
          const typeToPath: Record<string, string> = {
            sessions: '/sessions',
            skills: '/skills',
            memory: '/state',
            user: '/state',
            patterns: '/patterns',
            profiles: '/profiles',
            cron: '/cron',
            projects: '/projects',
            corrections: '/corrections',
            state: '/state',
            timeline: '/timeline',
            snapshots: '/snapshots',
            gateway: '/gateway',
            plugins: '/plugins',
            'model-info': '/model-info',
          }

          const healthTypes = new Set(['health', 'config', 'gateway', 'plugins', 'model-info'])

          // Silently revalidate matching SWR keys (keep stale data, update in background)
          changedTypes.forEach((dataType) => {
            if (healthTypes.has(dataType)) {
              revalidateHealth()
            }

            const path = typeToPath[dataType]
            if (path) {
              revalidatePath(`/api${path}`)
            }
          })

          // Also revalidate dashboard silently
          revalidatePath('/api/dashboard')
        }
      } catch (err) {
        console.warn('[WS] Failed to parse message:', err)
      }
    }

    ws.onclose = lose

    ws.onerror = () => {
      if (wsRef.current === ws) setStatus('error')
    }
  }, [revalidateHealth])

  useEffect(() => {
    connectRef.current = connect
  }, [connect])

  const sendMessage = useCallback((data: string) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(data)
    }
  }, [])

  useEffect(() => {
    connect()

    // Ask for a sign of life and replace the socket if there is none in time
    const check = (timeout: number) => {
      const ws = wsRef.current
      if (!ws) {
        connect()
        return
      }
      if (ws.readyState === WebSocket.CONNECTING) {
        if (Date.now() - pingSentAtRef.current < timeout) return
        loseRef.current()
        connect()
        return
      }
      ws.send('ping')
      pingSentAtRef.current = Date.now()
      clearTimeout(silenceTimeoutRef.current)
      silenceTimeoutRef.current = setTimeout(loseRef.current, timeout)
    }
    const checkNow = () => check(Math.max(URGENT_TIMEOUT_MS, 3 * roundTripRef.current))

    let tickedAt = Date.now()
    const tick = setInterval(() => {
      const now = Date.now()
      const paused = now - tickedAt
      tickedAt = now
      if (document.visibilityState !== 'hidden' && paused >= SLEPT_MS) {
        if (paused >= MISSED_POLL_MS) outdatedRef.current = true
        checkNow()
      } else if (now - pingSentAtRef.current >= HEARTBEAT_MS && !silenceTimeoutRef.current && wsRef.current) {
        check(ANSWER_TIMEOUT_MS)
      }
    }, TICK_MS)

    let hiddenAt = Date.now()
    const onVisibilityChange = () => {
      const now = Date.now()
      if (document.visibilityState === 'hidden') {
        hiddenAt = now
        return
      }
      tickedAt = now
      // Polling pauses in a hidden page, so after a while everything may be old
      if (now - hiddenAt >= MISSED_POLL_MS) outdatedRef.current = true
      else catchUp()
      checkNow()
    }
    document.addEventListener('visibilitychange', onVisibilityChange)
    window.addEventListener('online', checkNow)
    window.addEventListener('offline', checkNow)

    return () => {
      clearInterval(tick)
      document.removeEventListener('visibilitychange', onVisibilityChange)
      window.removeEventListener('online', checkNow)
      window.removeEventListener('offline', checkNow)
      clearTimeout(silenceTimeoutRef.current)
      if (reconnectTimeoutRef.current) {
        clearTimeout(reconnectTimeoutRef.current)
      }
      if (healthRefreshTimeoutRef.current) {
        clearTimeout(healthRefreshTimeoutRef.current)
      }
      const ws = wsRef.current
      wsRef.current = null
      ws?.close()
    }
  }, [connect])

  return { status, lastMessage, sendMessage }
}

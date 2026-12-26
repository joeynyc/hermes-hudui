import { useEffect, useRef, useCallback, useState } from 'react'
import { mutate } from 'swr'
import { inFlight } from './useApi'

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
const SILENT_REQUEST_MS = 18_000

// Paths that changed while the page was hidden, refetched once when it is shown.
const missedPaths = new Set<string>()

// Keys that changed while a request for them was still running.
const dueKeys = new Set<string>()

// Refetch matching keys now if mounted, otherwise on their next mount, or
// remember the paths while the page is hidden. SWR drops a response once a newer
// request has started, so changes arriving faster than responses would keep the
// page from ever updating: let a running request finish, then refetch once.
// Call `mutate` with the filter only: passing `undefined` as data clears the cache.
function revalidate(paths: string[]) {
  if (document.visibilityState === 'hidden') {
    paths.forEach((path) => missedPaths.add(path))
    return
  }
  mutate((key) => {
    if (typeof key !== 'string' || !paths.some((path) => key.startsWith(path))) return false
    const request = inFlight.get(key)
    if (!request) return true
    if (!dueKeys.has(key)) {
      dueKeys.add(key)
      // Its connection may have died without an error: the first answer wins.
      const retry = setTimeout(request.askAgain, SILENT_REQUEST_MS)
      const refetch = () => {
        clearTimeout(retry)
        // The timeout lets SWR take the response first.
        setTimeout(() => {
          dueKeys.delete(key)
          revalidate([key])
        })
      }
      request.done.then(refetch, refetch)
    }
    return false
  })
}

function catchUp() {
  const paths = [...missedPaths]
  missedPaths.clear()
  revalidate(paths)
}

export function useWebSocket(): UseWebSocketReturn {
  const [status, setStatus] = useState<WebSocketStatus>('disconnected')
  const [lastMessage, setLastMessage] = useState<WebSocketMessage | null>(null)
  const wsRef = useRef<WebSocket | null>(null)
  const reconnectTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const reconnectAttemptsRef = useRef(0)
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
      revalidate(['/api/health'])
      return
    }

    healthRefreshTimeoutRef.current = setTimeout(() => {
      lastHealthRefreshRef.current = Date.now()
      revalidate(['/api/health'])
    }, delay)
  }, [])

  useEffect(() => {
    document.addEventListener('visibilitychange', catchUp)
    return () => document.removeEventListener('visibilitychange', catchUp)
  }, [])

  const connect = useCallback(() => {
    if (wsRef.current?.readyState === WebSocket.OPEN) return

    setStatus('connecting')

    const ws = new WebSocket(WS_URL)
    wsRef.current = ws

    ws.onopen = () => {
      setStatus('connected')
      // Changes made while the socket was down were never announced.
      if (reconnectAttemptsRef.current > 0) {
        missedPaths.add('/api')
        catchUp()
      }
      reconnectAttemptsRef.current = 0
    }

    ws.onmessage = (event) => {
      try {
        // Handle plain text messages (like "pong") - skip them
        if (!event.data.startsWith('{')) {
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
              revalidate([`/api${path}`])
            }
          })

          // Also revalidate dashboard silently
          revalidate(['/api/dashboard'])
        }
      } catch (err) {
        console.warn('[WS] Failed to parse message:', err)
      }
    }

    ws.onclose = () => {
      setStatus('disconnected')
      wsRef.current = null

      // Exponential backoff reconnect
      const delay = Math.min(1000 * Math.pow(2, reconnectAttemptsRef.current), 30000)
      reconnectAttemptsRef.current++

      reconnectTimeoutRef.current = setTimeout(() => {
        connectRef.current()
      }, delay)
    }

    ws.onerror = () => {
      setStatus('error')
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

    // Heartbeat to keep connection alive
    const heartbeat = setInterval(() => {
      if (wsRef.current?.readyState === WebSocket.OPEN) {
        wsRef.current.send('ping')
      }
    }, 30000)

    return () => {
      clearInterval(heartbeat)
      if (reconnectTimeoutRef.current) {
        clearTimeout(reconnectTimeoutRef.current)
      }
      if (healthRefreshTimeoutRef.current) {
        clearTimeout(healthRefreshTimeoutRef.current)
      }
      wsRef.current?.close()
    }
  }, [connect])

  return { status, lastMessage, sendMessage }
}

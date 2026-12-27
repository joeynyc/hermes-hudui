import { useEffect, useRef, useCallback, useState } from 'react'
import { mutate } from 'swr'

interface WebSocketMessage {
  type: 'data_changed' | 'sessions_changed' | 'cache_invalidate' | 'connected' | 'disconnected'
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

// How long a request may hold up the next refetch of the session list
const SESSIONS_MAX_WAIT_MS = 20_000
// A file change refetches the dashboard as well, as often as every 5 seconds while
// an agent works. Session changes only add to that when it has been quiet.
const OVERVIEW_MIN_REFRESH_MS = 10_000
const OVERVIEW = '/api/dashboard/overview'

let refreshingSessions = false
let sessionsChangedAgain = false
let overviewTimer: ReturnType<typeof setTimeout> | undefined
let overviewRefreshedAt = 0

function noteDashboardRefresh() {
  clearTimeout(overviewTimer)
  overviewTimer = undefined
  overviewRefreshedAt = Date.now()
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

// The session list and an open transcript, but not search results
const isSessionKey = (key: unknown) =>
  typeof key === 'string' && /^\/api\/sessions(\?|$|\/[^/]+\/messages)/.test(key)

// Sessions or messages changed. One round at a time, and a pause as long as the
// round took, so that a busy agent does not fill up a slow connection.
async function refreshSessions() {
  if (document.visibilityState === 'hidden') {
    missedPaths.add('/api/sessions')
    missedPaths.add(OVERVIEW)
    return
  }

  overviewTimer ??= setTimeout(() => {
    noteDashboardRefresh()
    if (document.visibilityState === 'hidden') missedPaths.add(OVERVIEW)
    else mutate(OVERVIEW)
  }, Math.max(0, overviewRefreshedAt + OVERVIEW_MIN_REFRESH_MS - Date.now()))

  sessionsChangedAgain = true
  if (refreshingSessions) return
  refreshingSessions = true
  while (sessionsChangedAgain) {
    sessionsChangedAgain = false
    const started = Date.now()
    await Promise.race([mutate(isSessionKey), sleep(SESSIONS_MAX_WAIT_MS)])
    await sleep(Date.now() - started)
  }
  refreshingSessions = false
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
      revalidatePath('/api/health')
      return
    }

    healthRefreshTimeoutRef.current = setTimeout(() => {
      lastHealthRefreshRef.current = Date.now()
      revalidatePath('/api/health')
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
        if (data.type === 'sessions_changed') {
          void refreshSessions()
          return
        }
        setLastMessage(data)

        // Handle data change notifications
        if (data.type === 'data_changed') {
          const changedTypes = data.data_types || (data.data_type ? [data.data_type] : [])
          if (!changedTypes.length) return
          noteDashboardRefresh()

          // Map data types to API paths and trigger SWR revalidation
          const typeToPath: Record<string, string> = {
            sessions: '/sessions',
            skills: '/skills',
            memory: '/memory',
            user: '/memory',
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
            providers: '/providers',
            // Not `sudo`: every log line sends that, and /sudo searches all messages
            'sudo-config': '/sudo',
          }
          // Panels besides Profiles and Health that show values from config.yaml
          const configTypes = ['providers', 'model-info', 'gateway', 'sudo-config']
          const affectedTypes = changedTypes.includes('config') ? [...changedTypes, ...configTypes] : changedTypes

          const healthTypes = new Set(['health', 'config', 'gateway', 'plugins', 'model-info'])

          // Silently revalidate matching SWR keys (keep stale data, update in background)
          affectedTypes.forEach((dataType) => {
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

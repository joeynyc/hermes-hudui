import useSWR, { mutate } from 'swr'

interface Request {
  done: Promise<unknown>
  askAgain: () => void
}

/** Latest unfinished request per URL. */
export const inFlight = new Map<string, Request>()

const load = async (url: string, init: RequestInit) => {
  const res = await fetch(url, init)
  if (!res.ok) {
    const text = await res.text()
    throw new Error(`${res.status}: ${text}`)
  }
  return res.json()
}

const fetcher = (url: string) => {
  const first = new AbortController()
  let askAgain = () => {}
  const done = new Promise<any>((resolve, reject) => {
    load(url, { signal: first.signal }).then(resolve, reject)
    // 'no-store' because Chrome queues equal cacheable requests behind the first.
    askAgain = () => {
      load(url, { cache: 'no-store' }).then(resolve, reject).finally(() => first.abort())
    }
  }).finally(() => {
    if (inFlight.get(url)?.done === done) inFlight.delete(url)
  })
  inFlight.set(url, { done, askAgain })
  return done
}

export function useApi<T = any>(path: string | null, refreshInterval = 30000) {
  return useSWR<T>(path ? `/api${path}` : null, fetcher, {
    refreshInterval,
    revalidateOnFocus: false,
    dedupingInterval: 5000,
    errorRetryCount: 3,
    errorRetryInterval: 2000,
    keepPreviousData: true, // Keep showing old data while fetching new data
    onError: (err) => {
      console.warn(`[HUD] ${path || 'disabled'}: ${err.message}`)
    },
  })
}

/** Force-revalidate all SWR caches (for manual refresh) */
export function refreshAll() {
  mutate(
    (key) => typeof key === 'string' && key.startsWith('/api'),
    undefined,
    { revalidate: true }
  )
}

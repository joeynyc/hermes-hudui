import { useState, useCallback, useEffect, type ComponentProps, type ComponentType } from 'react'
import { useApi } from '../hooks/useApi'
import Panel, { Sparkline } from './Panel'
import type MessageBubbleComponent from './chat/MessageBubble'
import { useTranslation } from '../i18n'

const SESSION_ROWS = 15

type MessageRenderer = ComponentType<ComponentProps<typeof MessageBubbleComponent>>

function sourceColor(source: string) {
  return source === 'telegram' ? 'var(--hud-accent)' : 'var(--hud-primary)'
}

const hoverOn = (e: React.MouseEvent<HTMLButtonElement>) => { e.currentTarget.style.background = 'var(--hud-bg-hover)' }
const hoverOff = (e: React.MouseEvent<HTMLButtonElement>) => { e.currentTarget.style.background = 'transparent' }

// ── Transcript viewer ──────────────────────────────────────────────────────────

const PlainMessage: MessageRenderer = ({ role, content }) => (
  <div className={`mb-3 text-[14px] whitespace-pre-wrap ${role === 'user' ? 'text-right' : ''}`}>{content}</div>
)

/**
 * The markdown renderer is a large chunk: it downloads once the tab is on
 * screen, ready for the first transcript. Null until then; unformatted text if
 * it fails. State rather than React.lazy: Suspense holds a fallback for 300 ms.
 */
function useMessageBubble(tabReady: boolean) {
  const [component, setComponent] = useState<MessageRenderer | null>(null)
  useEffect(() => {
    if (!tabReady) return
    // A separate catch: Vite wraps the first then(), so a failure handler passed
    // to it would miss a failed download of the chunk's stylesheet.
    import('./chat/MessageBubble')
      .then(m => setComponent(() => m.default))
      .catch(() => setComponent(() => PlainMessage))
  }, [tabReady])
  return component
}

function TranscriptViewer({ sessionId, MessageBubble, onClose }: { sessionId: string; MessageBubble: MessageRenderer | null; onClose: () => void }) {
  const { t } = useTranslation()
  const { data, isLoading: isFetching } = useApi(`/sessions/${sessionId}/messages`, 0)
  const isLoading = isFetching || !MessageBubble

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center" style={{ background: 'rgba(0,0,0,0.7)' }}>
      <div
        className="flex flex-col w-full max-w-3xl mx-4 rounded"
        style={{
          background: 'var(--hud-bg-panel)',
          border: '1px solid var(--hud-border)',
          maxHeight: '80vh',
          boxShadow: '0 8px 40px rgba(0,0,0,0.6)',
        }}
      >
        {/* Header */}
        <div
          className="flex items-center justify-between px-4 py-2 shrink-0 border-b"
          style={{ borderColor: 'var(--hud-border)' }}
        >
          <div>
            <span className="text-[13px] uppercase tracking-widest" style={{ color: 'var(--hud-primary)' }}>
              {data?.title || sessionId.slice(0, 8)}
            </span>
            {data?.source && (
              <span className="ml-2 text-[11px]" style={{ color: 'var(--hud-text-dim)' }}>
                {data.source}
              </span>
            )}
          </div>
          <button
            onClick={onClose}
            className="text-[13px] px-2 py-0.5 cursor-pointer"
            style={{ color: 'var(--hud-text-dim)' }}
          >
            ✕ {t('sessions.close')}
          </button>
        </div>

        {/* Messages */}
        <div className="flex-1 overflow-y-auto px-4 py-3">
          {isLoading && (
            <div className="text-[13px] animate-pulse" style={{ color: 'var(--hud-text-dim)' }}>
              {t('sessions.loadingTranscript')}
            </div>
          )}
          {!isLoading && data?.messages?.length === 0 && (
            <div className="text-[13px]" style={{ color: 'var(--hud-text-dim)' }}>
              {t('sessions.noMessages')}
            </div>
          )}
          {!isLoading && data?.messages?.map((msg: any) => (
            <div key={msg.id}>
              <MessageBubble role={msg.role} content={msg.content} />
              {msg.token_count > 0 && (
                <div className="text-[10px] mb-1 text-right" style={{ color: 'var(--hud-text-dim)', marginTop: '-8px' }}>
                  {msg.token_count.toLocaleString()} {t('sessions.tokens')}
                </div>
              )}
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}

// ── Search results ─────────────────────────────────────────────────────────────

function SearchResults({ query, onSelect }: { query: string; onSelect: (id: string) => void }) {
  const { t } = useTranslation()
  const { data, isLoading } = useApi(`/sessions/search?q=${encodeURIComponent(query)}`, 0)

  if (isLoading) {
    return <div className="text-[13px] animate-pulse py-2" style={{ color: 'var(--hud-text-dim)' }}>{t('sessions.searching')}</div>
  }

  const results = data || []

  if (!results.length) {
    return <div className="text-[13px] py-2" style={{ color: 'var(--hud-text-dim)' }}>{t('sessions.noResultsFor')} "{query}"</div>
  }

  return (
    <div className="space-y-0.5">
      {results.map((r: any) => (
        <button
          key={r.session_id}
          onClick={() => onSelect(r.session_id)}
          className="w-full text-left px-2 py-1.5 text-[13px] cursor-pointer"
          style={{
            borderBottom: '1px solid var(--hud-border)',
            background: 'transparent',
          }}
          onMouseEnter={hoverOn}
          onMouseLeave={hoverOff}
        >
          <div className="flex items-center gap-2">
            <span
              className="w-1.5 h-1.5 rounded-full flex-shrink-0"
              style={{ background: sourceColor(r.source) }}
            />
            <span className="flex-1 truncate">{r.title}</span>
            <span className="text-[11px] shrink-0" style={{ color: 'var(--hud-text-dim)' }}>
              {r.match_type === 'content' ? t('sessions.matchContent') : t('sessions.matchTitle')}
            </span>
          </div>
          {r.snippet && (
            <div className="mt-0.5 ml-3.5 text-[11px] truncate" style={{ color: 'var(--hud-text-dim)' }}>
              {r.snippet}
            </div>
          )}
        </button>
      ))}
    </div>
  )
}

// ── Main panel ─────────────────────────────────────────────────────────────────

export default function SessionsPanel() {
  const { t } = useTranslation()
  const { data } = useApi(`/sessions?limit=${SESSION_ROWS}`, 30000)
  const MessageBubble = useMessageBubble(!!data)
  const [activeTranscript, setActiveTranscript] = useState<string | null>(null)
  const [searchQuery, setSearchQuery] = useState('')
  const [submittedQuery, setSubmittedQuery] = useState('')

  const handleSearch = useCallback((e: React.SyntheticEvent) => {
    e.preventDefault()
    setSubmittedQuery(searchQuery.trim())
  }, [searchQuery])

  const handleClearSearch = useCallback(() => {
    setSearchQuery('')
    setSubmittedQuery('')
  }, [])

  // No data yet: first load, or it failed and SWR is about to retry
  if (!data) {
    return <Panel title={t('sessions.title')} className="col-span-full"><div className="glow text-[13px] animate-pulse">{t('sessions.loading')}</div></Panel>
  }

  const sessions = data.sessions || []
  const dailyStats = data.daily_stats || []
  const bySource = data.by_source || {}
  const dailyMessages = dailyStats.map((d: any) => d.messages)
  const dailySessions = dailyStats.map((d: any) => d.sessions)

  const showSearch = submittedQuery.length > 0

  return (
    <>
      {/* Transcript modal */}
      {activeTranscript && (
        <TranscriptViewer
          sessionId={activeTranscript}
          MessageBubble={MessageBubble}
          onClose={() => setActiveTranscript(null)}
        />
      )}

      <Panel title={t('sessions.activity')} className="col-span-2">
        <div className="flex gap-6 mb-3 text-[13px]">
          <div>
            <span className="stat-value text-base">{data.total_sessions || 0}</span>
            <span className="stat-label ml-1">{t('sessions.sessions')}</span>
          </div>
          <div>
            <span className="stat-value text-base">{(data.total_messages || 0).toLocaleString()}</span>
            <span className="stat-label ml-1">{t('sessions.messages')}</span>
          </div>
          <div>
            <span className="stat-value text-base">{(data.total_tokens || 0).toLocaleString()}</span>
            <span className="stat-label ml-1">{t('sessions.tokensLabel')}</span>
          </div>
          {Object.entries(bySource).map(([src, count]: any) => (
            <div key={src}>
              <span style={{ color: 'var(--hud-accent)' }}>{count}</span>
              <span className="stat-label ml-1">{src}</span>
            </div>
          ))}
        </div>
        <div className="mb-2">
          <div className="text-[13px] uppercase tracking-wider mb-1" style={{ color: 'var(--hud-text-dim)' }}>{t('sessions.messagesPerDay')}</div>
          <Sparkline values={dailyMessages} width={500} height={50} />
        </div>
        <div>
          <div className="text-[13px] uppercase tracking-wider mb-1" style={{ color: 'var(--hud-text-dim)' }}>{t('sessions.sessionsPerDay')}</div>
          <Sparkline values={dailySessions} width={500} height={30} />
        </div>
      </Panel>

      <Panel title={t('sessions.title')}>
        {/* Search bar */}
        <form onSubmit={handleSearch} className="flex gap-1 mb-2">
          <input
            type="text"
            value={searchQuery}
            onChange={e => setSearchQuery(e.target.value)}
            placeholder={t('sessions.searchSessions')}
            className="flex-1 px-2 py-1 text-[13px] outline-none"
            style={{
              background: 'var(--hud-bg-deep)',
              border: '1px solid var(--hud-border)',
              color: 'var(--hud-text)',
            }}
          />
          {submittedQuery ? (
            <button
              type="button"
              onClick={handleClearSearch}
              className="px-2 py-1 text-[12px] cursor-pointer"
              style={{ background: 'var(--hud-bg-hover)', color: 'var(--hud-text-dim)', border: '1px solid var(--hud-border)' }}
            >
              ✕
            </button>
          ) : (
            <button
              type="submit"
              disabled={!searchQuery.trim()}
              className="px-2 py-1 text-[12px] cursor-pointer disabled:opacity-40"
              style={{ background: 'var(--hud-primary)', color: 'var(--hud-bg-deep)', border: 'none' }}
            >
              {t('sessions.search')}
            </button>
          )}
        </form>

        {/* Search results or session list */}
        {showSearch ? (
          <SearchResults query={submittedQuery} onSelect={id => { setActiveTranscript(id); handleClearSearch() }} />
        ) : (
          <div className="space-y-0.5 text-[13px]">
            {sessions.map((s: any) => (
              <button
                key={s.id}
                onClick={() => setActiveTranscript(s.id)}
                className="w-full flex items-center gap-2 py-0.5 text-left cursor-pointer"
                style={{ borderBottom: '1px solid var(--hud-border)', background: 'transparent' }}
                onMouseEnter={hoverOn}
                onMouseLeave={hoverOff}
                title={s.last_activity_description || t('sessions.clickToRead')}
              >
                <span className="w-2 h-2 rounded-full flex-shrink-0"
                  style={{ background: sourceColor(s.source) }} />
                <span className="flex-1 truncate">{s.title || s.id.slice(0, 8)}</span>
                {s.pinned && <span className="text-[10px] uppercase" style={{ color: 'var(--hud-accent)' }}>{t('sessions.pinned')}</span>}
                {s.hidden && <span className="text-[10px] uppercase" style={{ color: 'var(--hud-text-dim)' }}>{t('sessions.hidden')}</span>}
                {s.profile_name && <span className="text-[11px] shrink-0" style={{ color: 'var(--hud-text-dim)' }}>{s.profile_name}</span>}
                {s.model && <span className="text-[11px] shrink-0 truncate max-w-[9rem]" style={{ color: 'var(--hud-text-dim)' }}>{s.model}</span>}
                {s.handoff_state && <span className="text-[10px] uppercase shrink-0" style={{ color: 'var(--hud-warning)' }}>{s.handoff_platform || s.handoff_state}</span>}
                <span className="tabular-nums" style={{ color: 'var(--hud-text-dim)' }}>
                  {s.message_count}m {s.tool_call_count}t
                </span>
              </button>
            ))}
          </div>
        )}
      </Panel>
    </>
  )
}

import { useEffect, useLayoutEffect, useRef } from 'react'
import type { UIMessage } from 'ai'
import { isTextUIPart, isReasoningUIPart, isToolUIPart } from 'ai'
import MessageBubble from './MessageBubble'
import ToolCallCard from './ToolCallCard'
import ReasoningBlock from './ReasoningBlock'

interface MessageThreadProps {
  messages: UIMessage[]
  isStreaming: boolean
  onRegenerate?: (messageId: string) => void
}

// The final answer can differ from the text that was streamed. A 'data-replaced'
// part then takes back all text since the last tool call.
function isReplaced(message: UIMessage, partIndex: number) {
  const next = message.parts.slice(partIndex + 1).find((p) => isToolUIPart(p) || p.type === 'data-replaced')
  return next?.type === 'data-replaced'
}

export default function MessageThread({ messages, isStreaming, onRegenerate }: MessageThreadProps) {
  const threadRef = useRef<HTMLDivElement>(null)
  const bottomRef = useRef<HTMLDivElement>(null)
  const openedRef = useRef(false)

  // Open at the newest message, before the first paint; auto-scroll to later ones
  useLayoutEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: openedRef.current ? 'smooth' : 'auto' })
    openedRef.current = true
  }, [messages])

  // The diagnostics row below loads later and shrinks the thread: stay at the bottom
  useEffect(() => {
    const thread = threadRef.current
    if (!thread) return
    let height = thread.clientHeight
    const observer = new ResizeObserver(() => {
      if (thread.scrollHeight - thread.scrollTop - height <= 1) thread.scrollTop = thread.scrollHeight
      height = thread.clientHeight
    })
    observer.observe(thread)
    return () => observer.disconnect()
  }, [])

  return (
    <div ref={threadRef} className="flex-1 overflow-y-auto p-2 space-y-1">
      {messages.length === 0 ? (
        <div className="h-full flex items-center justify-center">
          <div className="text-center" style={{ color: 'var(--hud-text-dim)' }}>
            <div className="text-[14px] mb-1">No messages yet</div>
            <div className="text-[12px]">Start a conversation below</div>
          </div>
        </div>
      ) : (
        messages.map((message, msgIndex) => {
          const isLastMessage = msgIndex === messages.length - 1
          const isStreamingThis = isStreaming && isLastMessage && message.role === 'assistant'

          return (
            <div key={message.id}>
              {message.parts.map((part, partIndex) => {
                if (isReasoningUIPart(part)) {
                  return <ReasoningBlock key={partIndex} content={part.text} />
                }
                if (isToolUIPart(part)) {
                  return <ToolCallCard key={partIndex} part={part} isActive={isStreamingThis} />
                }
                if (isTextUIPart(part) && part.text && !isReplaced(message, partIndex)) {
                  return (
                    <MessageBubble
                      key={partIndex}
                      role={message.role as 'user' | 'assistant'}
                      content={part.text}
                      isStreaming={isStreamingThis && part.state === 'streaming'}
                    />
                  )
                }
                return null
              })}
              {isLastMessage && message.role === 'assistant' && !isStreaming && onRegenerate && (
                <div className="flex justify-start pl-1 mt-0.5">
                  <button
                    onClick={() => onRegenerate(message.id)}
                    className="px-2 py-0.5 text-[11px] cursor-pointer opacity-50 hover:opacity-100 transition-opacity"
                    style={{
                      color: 'var(--hud-text-dim)',
                      border: '1px solid var(--hud-border)',
                      background: 'transparent',
                    }}
                  >
                    ↻ Regenerate
                  </button>
                </div>
              )}
            </div>
          )
        })
      )}
      <div ref={bottomRef} />
    </div>
  )
}

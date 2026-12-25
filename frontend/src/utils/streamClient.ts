import { getToken } from '@/utils/auth'
import { silentRefreshAccessToken } from '@/utils/request'

function normalizeToken(raw: string | null | undefined): string | undefined {
  if (!raw) return undefined
  const cleaned = raw.trim().replace(/^["']|["']$/g, '').trim()
  return cleaned || undefined
}

export function resolveAuthToken(): string | undefined {
  let storageToken: string | null = null
  try {
    storageToken =
      typeof localStorage !== 'undefined'
        ? localStorage.getItem('docmind_token') || localStorage.getItem('paicongming_token')
        : null
  } catch {
    storageToken = null
  }
  return normalizeToken(storageToken) || normalizeToken(getToken())
}

function throwIfAborted(signal?: AbortSignal | null): void {
  if (signal?.aborted) {
    throw new DOMException('The operation was aborted.', 'AbortError')
  }
}

export interface SSEFrame<T = unknown> {
  event: string
  data: T
  id?: string
}

export interface SSEFrameParserOptions {
  defaultEvent?: string
  skipDoneSentinel?: boolean
  onId?: (id: string) => void
}

export interface SSEFrameParser<T = unknown> {
  push: (chunk: string) => SSEFrame<T>[]
  flush: () => SSEFrame<T>[]
}

export function createSSEFrameParser<T = unknown>(
  options: SSEFrameParserOptions = {},
): SSEFrameParser<T> {
  const defaultEvent = options.defaultEvent ?? 'message'
  const skipDoneSentinel = options.skipDoneSentinel ?? false
  const onId = options.onId
  let buffer = ''
  let currentEvent = defaultEvent
  let currentId: string | undefined

  const processLines = (lines: string[]): SSEFrame<T>[] => {
    const frames: SSEFrame<T>[] = []
    for (const rawLine of lines) {
      const line = rawLine.endsWith('\r') ? rawLine.slice(0, -1) : rawLine
      if (!line) {
        currentEvent = defaultEvent
        currentId = undefined
        continue
      }
      if (line.startsWith(':')) {
        continue
      }
      if (line.startsWith('id:')) {
        const parsedId = line.slice(3).trim()
        if (parsedId) {
          currentId = parsedId
          onId?.(parsedId)
        }
        continue
      }
      if (line.startsWith('event:')) {
        currentEvent = line.slice(6).trim() || defaultEvent
        continue
      }
      if (line.startsWith('data:')) {
        const jsonStr = line.slice(5).trim()
        const frameEvent = currentEvent
        const frameId = currentId
        currentEvent = defaultEvent
        currentId = undefined
        if (!jsonStr || (skipDoneSentinel && jsonStr === '[DONE]')) {
          continue
        }
        try {
          const parsed = JSON.parse(jsonStr) as T
          frames.push(
            frameId !== undefined
              ? { event: frameEvent, data: parsed, id: frameId }
              : { event: frameEvent, data: parsed },
          )
        } catch {
          // 跳过格式异常或非 JSON 的 data 帧，保证后续合法帧继续投递
        }
      }
    }
    return frames
  }

  return {
    push(chunk: string): SSEFrame<T>[] {
      if (!chunk) return []
      buffer += chunk
      const lines = buffer.split('\n')
      buffer = lines.pop() ?? ''
      return processLines(lines)
    },
    flush(): SSEFrame<T>[] {
      if (!buffer) return []
      const remaining = buffer
      buffer = ''
      return processLines([remaining])
    },
  }
}

function toHeaderRecord(headers?: HeadersInit): Record<string, string> {
  const result: Record<string, string> = {}
  if (!headers) return result
  if (typeof Headers !== 'undefined' && headers instanceof Headers) {
    headers.forEach((value, key) => {
      result[key] = value
    })
  } else if (Array.isArray(headers)) {
    for (const [key, value] of headers) {
      result[key] = value
    }
  } else {
    for (const [key, value] of Object.entries(headers)) {
      if (value !== undefined) result[key] = String(value)
    }
  }
  return result
}

function hasHeader(headers: Record<string, string>, targetKey: string): boolean {
  const lower = targetKey.toLowerCase()
  return Object.keys(headers).some((k) => k.toLowerCase() === lower)
}

function withAuthorization(
  headers: Record<string, string>,
  token: string,
): Record<string, string> {
  const next: Record<string, string> = {}
  for (const [key, value] of Object.entries(headers)) {
    if (key.toLowerCase() !== 'authorization') {
      next[key] = value
    }
  }
  next.Authorization = `Bearer ${token}`
  return next
}

export async function fetchWithAuthRefresh(
  input: RequestInfo | URL,
  init: RequestInit = {},
): Promise<Response> {
  const baseHeaders = toHeaderRecord(init.headers)
  if (!hasHeader(baseHeaders, 'Authorization')) {
    const token = resolveAuthToken()
    if (token) {
      baseHeaders.Authorization = `Bearer ${token}`
    }
  }

  const response = await fetch(input, { ...init, headers: baseHeaders })
  if (response.status !== 401) {
    return response
  }
  throwIfAborted(init.signal)

  let refreshedRaw: string | undefined
  try {
    refreshedRaw = await silentRefreshAccessToken()
  } catch {
    throwIfAborted(init.signal)
    return response
  }

  throwIfAborted(init.signal)
  const freshToken = normalizeToken(refreshedRaw)
  if (!freshToken) {
    return response
  }

  await Promise.resolve(response.body?.cancel?.()).catch(() => {})
  throwIfAborted(init.signal)
  const retryHeaders = withAuthorization(baseHeaders, freshToken)
  return fetch(input, { ...init, headers: retryHeaders })
}

export interface ConsumeSSEStreamOptions extends SSEFrameParserOptions {
  signal?: AbortSignal
}

export async function consumeSSEStream<T = unknown>(
  response: Response,
  onFrame: (frame: SSEFrame<T>) => void,
  options: ConsumeSSEStreamOptions = {},
): Promise<void> {
  const reader = response.body?.getReader()
  if (!reader) return

  const decoder = new TextDecoder('utf-8')
  const parser = createSSEFrameParser<T>(options)

  try {
    while (true) {
      if (options.signal?.aborted) {
        await Promise.resolve(reader.cancel?.()).catch(() => {})
        break
      }
      const { done, value } = await reader.read()
      if (options.signal?.aborted) {
        await Promise.resolve(reader.cancel?.()).catch(() => {})
        break
      }
      if (done) {
        const tail = decoder.decode()
        if (tail) {
          for (const frame of parser.push(tail)) {
            onFrame(frame)
          }
        }
        for (const frame of parser.flush()) {
          onFrame(frame)
        }
        break
      }
      const text = decoder.decode(value, { stream: true })
      for (const frame of parser.push(text)) {
        onFrame(frame)
      }
    }
  } finally {
    reader.releaseLock?.()
  }
}

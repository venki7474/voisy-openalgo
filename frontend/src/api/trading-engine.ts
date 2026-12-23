import type {
  CommandResult,
  CycleResult,
  EngineBias,
  EngineStrategy,
  EngineYamlConfig,
  ManagedProcessActionResult,
  ManagedProcessId,
  ManagedProcessInfo,
  ProcessLogsResponse,
  ReconcileResult,
  RuntimeConfig,
  RuntimeConfigUpdate,
  ScannerRunResult,
  StartTaskPayload,
  StrategyCatalogItem,
  StrategySourceDetail,
  StrategyTemplate,
  StrategyValidationResult,
  TakeoverTaskPayload,
  TaskActionResult,
  TokenCheckResult,
  TradingEngineAnalysisResponse,
  TradingEngineConfig,
  TradingEngineOverview,
  TradingEnginePendingResponse,
  TradingEnginePositionsResponse,
  TradingEngineSettings,
  TradingEngineStatusResponse,
  TradingEngineWatchlistResponse,
  WatchlistData,
} from '@/types/trading-engine'
import { webClient } from './client'

interface Envelope<T> {
  status: 'success' | 'error'
  data?: T
  code?: string
  message?: string
}

export class TradingEngineApiError extends Error {
  code: string

  constructor(message: string, code = 'engine_error') {
    super(message)
    this.name = 'TradingEngineApiError'
    this.code = code
  }
}

function unwrap<T>(envelope: Envelope<T>): T {
  if (envelope.status !== 'success' || envelope.data === undefined) {
    throw new TradingEngineApiError(
      envelope.message || 'The Trading Engine could not complete that request.',
      envelope.code || 'engine_error'
    )
  }
  return envelope.data
}

function extractAxiosError(err: unknown): never {
  if (err instanceof TradingEngineApiError) {
    throw err
  }
  const axiosErr = err as {
    response?: { data?: { message?: string; code?: string } }
    message?: string
  }
  const msg =
    axiosErr.response?.data?.message ||
    'Could not reach the Trading Engine right now. Try again in a moment.'
  const code = axiosErr.response?.data?.code || 'engine_error'
  throw new TradingEngineApiError(msg, code)
}

async function get<T>(path: string, params?: Record<string, unknown>): Promise<T> {
  try {
    const res = await webClient.get<Envelope<T>>(`/trading-engine/api${path}`, { params })
    return unwrap(res.data)
  } catch (err) {
    extractAxiosError(err)
  }
}

async function post<T>(path: string, body?: Record<string, unknown>): Promise<T> {
  try {
    const res = await webClient.post<Envelope<T>>(`/trading-engine/api${path}`, body ?? {})
    return unwrap(res.data)
  } catch (err) {
    extractAxiosError(err)
  }
}

async function put<T>(path: string, body?: Record<string, unknown>): Promise<T> {
  try {
    const res = await webClient.put<Envelope<T>>(`/trading-engine/api${path}`, body ?? {})
    return unwrap(res.data)
  } catch (err) {
    extractAxiosError(err)
  }
}

async function del<T>(path: string): Promise<T> {
  try {
    const res = await webClient.delete<Envelope<T>>(`/trading-engine/api${path}`)
    return unwrap(res.data)
  } catch (err) {
    extractAxiosError(err)
  }
}

export const tradingEngineApi = {
  getSettings: () => get<TradingEngineSettings>('/settings'),
  getOverview: () => get<TradingEngineOverview>('/overview'),
  getStatus: () => get<TradingEngineStatusResponse>('/status'),
  getPositions: (limit = 50) => get<TradingEnginePositionsResponse>('/positions', { limit }),
  getAnalysis: () => get<TradingEngineAnalysisResponse>('/analyze'),
  getWatchlist: () => get<TradingEngineWatchlistResponse>('/watchlist'),
  getPendingCatalysts: () => get<TradingEnginePendingResponse>('/scanner/pending'),
  getConfig: () => get<TradingEngineConfig>('/config'),

  startTask: (symbol: string, payload: StartTaskPayload) =>
    post<TaskActionResult>(
      `/tasks/${encodeURIComponent(symbol.trim().toUpperCase())}/start`,
      payload as unknown as Record<string, unknown>
    ),
  takeoverTask: (symbol: string, payload: TakeoverTaskPayload) =>
    post<TaskActionResult>(
      `/tasks/${encodeURIComponent(symbol.trim().toUpperCase())}/takeover`,
      payload as unknown as Record<string, unknown>
    ),
  stopTask: (symbol: string) =>
    post<TaskActionResult>(`/tasks/${encodeURIComponent(symbol.trim().toUpperCase())}/stop`),
  exitTask: (symbol: string) =>
    post<TaskActionResult>(`/tasks/${encodeURIComponent(symbol.trim().toUpperCase())}/exit`),
  cleanupTasks: () => post<{ deleted: number; message: string }>('/tasks/cleanup'),

  runCycle: () => post<CycleResult>('/cycle'),
  reconcile: () => post<ReconcileResult>('/reconcile'),
  checkSession: () => post<TokenCheckResult>('/check-session'),
  runCommand: (text: string) => post<CommandResult>('/command', { text }),

  runScanner: (options?: { notify?: boolean; demo?: boolean }) =>
    post<ScannerRunResult>('/scanner/run', {
      notify: Boolean(options?.notify),
      demo: Boolean(options?.demo),
    }),
  approvePending: (payload?: { symbols?: string[]; product?: 'CNC' | 'MIS'; interval?: string }) =>
    post<{ message: string; watchlist: WatchlistData }>('/scanner/approve', payload ?? {}),
  rejectPending: () => post<{ message: string; watchlist: WatchlistData }>('/scanner/reject'),
  approveCatalyst: (symbol: string, bias: EngineBias, category?: string) =>
    post<{ message: string; watchlist: WatchlistData }>(
      `/scanner/catalysts/${encodeURIComponent(symbol.trim().toUpperCase())}/approve`,
      { bias, category }
    ),
  ignoreCatalyst: (symbol: string) =>
    post<{ message: string; watchlist: WatchlistData }>(
      `/scanner/catalysts/${encodeURIComponent(symbol.trim().toUpperCase())}/ignore`
    ),

  addWatchlist: (payload: {
    symbol: string
    strategy?: EngineStrategy
    product?: 'CNC' | 'MIS'
    interval?: string | null
  }) => post<{ message: string; watchlist: WatchlistData }>('/watchlist', payload),
  removeWatchlist: (symbol: string) =>
    del<{ message: string; watchlist: WatchlistData }>(
      `/watchlist/${encodeURIComponent(symbol.trim().toUpperCase())}`
    ),

  // Managed processes, logs & configuration
  getRuntimeConfig: () => get<RuntimeConfig>('/config/runtime'),
  saveRuntimeConfig: (payload: RuntimeConfigUpdate) =>
    post<RuntimeConfig>('/config/runtime', payload as unknown as Record<string, unknown>),
  getYamlConfig: () => get<EngineYamlConfig>('/config/yaml'),
  saveYamlConfig: (payload: { raw_yaml?: string; patch?: Record<string, unknown> }) =>
    post<EngineYamlConfig>('/config/yaml', payload),

  getProcesses: () => get<{ processes: ManagedProcessInfo[] }>('/processes'),
  startProcess: (processId: ManagedProcessId, options?: Record<string, unknown>) =>
    post<ManagedProcessActionResult>(`/processes/${processId}/start`, options ?? {}),
  stopProcess: (processId: ManagedProcessId) =>
    post<ManagedProcessActionResult>(`/processes/${processId}/stop`),
  restartProcess: (processId: ManagedProcessId, options?: Record<string, unknown>) =>
    post<ManagedProcessActionResult>(`/processes/${processId}/restart`, options ?? {}),
  getProcessLogs: (processId: ManagedProcessId, lines = 300) =>
    get<ProcessLogsResponse>(`/processes/${processId}/logs`, { lines }),
  clearProcessLogs: (processId: ManagedProcessId) =>
    post<{ process_id: string; message: string }>(`/processes/${processId}/logs/clear`),

  // Strategy library CRUD
  getStrategies: () => get<{ strategies: StrategyCatalogItem[] }>('/strategies'),
  getStrategyTemplates: () => get<{ templates: StrategyTemplate[] }>('/strategies/templates'),
  getStrategySource: (filename: string) =>
    get<StrategySourceDetail>(`/strategies/${encodeURIComponent(filename)}`),
  validateStrategy: (code: string, name?: string) =>
    post<StrategyValidationResult>('/strategies/validate', { code, name }),
  createStrategy: (payload: {
    name: string
    code: string
    symbols?: string
    product?: 'CNC' | 'MIS'
    quantity?: number
    enabled?: boolean
    register_in_yaml?: boolean
  }) => post<{ message: string; strategy: StrategySourceDetail }>('/strategies', payload),
  updateStrategy: (filename: string, payload: { code?: string; enabled?: boolean }) =>
    put<{ message: string; strategy: StrategySourceDetail }>(
      `/strategies/${encodeURIComponent(filename)}`,
      payload
    ),
  deleteStrategy: (filename: string) =>
    del<{ message: string; filename: string }>(`/strategies/${encodeURIComponent(filename)}`),
}

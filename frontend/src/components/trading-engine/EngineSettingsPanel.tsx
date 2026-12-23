import { useQuery } from '@tanstack/react-query'
import { CheckCircle2, FileCode2, Loader2, RefreshCw, Save, Settings, XCircle } from 'lucide-react'
import { useEffect, useState } from 'react'
import { tradingEngineApi } from '@/api/trading-engine'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Textarea } from '@/components/ui/textarea'
import type { RuntimeConfig, RuntimeConfigUpdate } from '@/types/trading-engine'
import { showToast } from '@/utils/toast'

interface EngineSettingsPanelProps {
  runtimeConfig?: RuntimeConfig
  isLoading: boolean
  busyKey: string | null
  onSaveRuntime: (payload: RuntimeConfigUpdate) => Promise<void>
  onSaveYaml: (payload: { raw_yaml?: string; patch?: Record<string, unknown> }) => Promise<void>
}

export function EngineSettingsPanel({
  runtimeConfig,
  isLoading,
  busyKey,
  onSaveRuntime,
  onSaveYaml,
}: EngineSettingsPanelProps) {
  // Runtime settings form state
  const [connectionMode, setConnectionMode] = useState<'managed' | 'external'>('managed')
  const [engineDir, setEngineDir] = useState('')
  const [externalUrl, setExternalUrl] = useState('')
  const [executionMode, setExecutionMode] = useState<'dry_run' | 'live'>('dry_run')
  const [apiHost, setApiHost] = useState('127.0.0.1')
  const [apiPort, setApiPort] = useState('8787')
  const [engineApiToken, setEngineApiToken] = useState('')
  const [openalgoHost, setOpenalgoHost] = useState('http://127.0.0.1:5000')
  const [useSessionKey, setUseSessionKey] = useState(true)
  const [openalgoApiKey, setOpenalgoApiKey] = useState('')
  const [logLevel, setLogLevel] = useState<'DEBUG' | 'INFO' | 'WARNING' | 'ERROR'>('INFO')
  const [telegramEnabled, setTelegramEnabled] = useState(false)
  const [telegramToken, setTelegramToken] = useState('')
  const [telegramAllowedIds, setTelegramAllowedIds] = useState('')
  const [telegramDefaultId, setTelegramDefaultId] = useState('')
  const [slmEnabled, setSlmEnabled] = useState(false)
  const [ollamaHost, setOllamaHost] = useState('http://localhost:11434')
  const [slmModel, setSlmModel] = useState('qwen2.5:1.5b')

  // YAML settings state
  const [yamlMode, setYamlMode] = useState<'quick' | 'raw'>('quick')
  const [rawYaml, setRawYaml] = useState('')

  // Quick YAML fields
  const [maxDailyLoss, setMaxDailyLoss] = useState('15000')
  const [maxTradesPerDay, setMaxTradesPerDay] = useState('12')
  const [maxConcurrent, setMaxConcurrent] = useState('3')
  const [maxLossPerTrade, setMaxLossPerTrade] = useState('4000')
  const [cooldownSeconds, setCooldownSeconds] = useState('180')
  const [pollInterval, setPollInterval] = useState('30')
  const [activeStart, setActiveStart] = useState('09:00')
  const [activeEnd, setActiveEnd] = useState('16:00')
  const [misSquareOff, setMisSquareOff] = useState('15:10')
  const [scannerEnabled, setScannerEnabled] = useState(true)
  const [scannerMinOrderCr, setScannerMinOrderCr] = useState('25')
  const [scannerMaxGap, setScannerMaxGap] = useState('6.5')

  useEffect(() => {
    if (!runtimeConfig) return
    setConnectionMode(runtimeConfig.connection_mode)
    setEngineDir(runtimeConfig.engine_dir)
    setExternalUrl(runtimeConfig.external_url)
    setExecutionMode(runtimeConfig.execution_mode)
    setApiHost(runtimeConfig.api_host)
    setApiPort(String(runtimeConfig.api_port))
    setOpenalgoHost(runtimeConfig.openalgo_host)
    setUseSessionKey(runtimeConfig.use_openalgo_session_key)
    setLogLevel(runtimeConfig.log_level)
    setTelegramEnabled(runtimeConfig.telegram_enabled)
    setTelegramAllowedIds(runtimeConfig.telegram_allowed_chat_ids)
    setTelegramDefaultId(runtimeConfig.telegram_default_chat_id)
    setSlmEnabled(runtimeConfig.slm_enabled)
    setOllamaHost(runtimeConfig.ollama_host)
    setSlmModel(runtimeConfig.slm_model)
  }, [runtimeConfig])

  const yamlQuery = useQuery({
    queryKey: ['trading-engine', 'yaml-config'],
    queryFn: tradingEngineApi.getYamlConfig,
    enabled: Boolean(runtimeConfig?.engine_dir_valid),
  })

  useEffect(() => {
    if (!yamlQuery.data) return
    setRawYaml(yamlQuery.data.raw_yaml)
    const p = yamlQuery.data.parsed || {}
    const risk = (p.risk as Record<string, unknown>) || {}
    const svc = (p.service as Record<string, unknown>) || {}
    const scan = (p.premarket_scanner as Record<string, unknown>) || {}

    if (risk.max_daily_loss !== undefined) setMaxDailyLoss(String(risk.max_daily_loss))
    if (risk.max_trades_per_day !== undefined) setMaxTradesPerDay(String(risk.max_trades_per_day))
    if (risk.max_concurrent_positions !== undefined)
      setMaxConcurrent(String(risk.max_concurrent_positions))
    if (risk.max_loss_per_trade !== undefined) setMaxLossPerTrade(String(risk.max_loss_per_trade))
    if (risk.cooldown_seconds !== undefined) setCooldownSeconds(String(risk.cooldown_seconds))
    if (svc.poll_interval_seconds !== undefined) setPollInterval(String(svc.poll_interval_seconds))
    if (svc.active_start !== undefined) setActiveStart(String(svc.active_start))
    if (svc.active_end !== undefined) setActiveEnd(String(svc.active_end))
    if (svc.intraday_square_off_time !== undefined)
      setMisSquareOff(String(svc.intraday_square_off_time))
    if (scan.enabled !== undefined) setScannerEnabled(Boolean(scan.enabled))
    if (scan.min_order_value_cr !== undefined) setScannerMinOrderCr(String(scan.min_order_value_cr))
    if (scan.max_gap_up_pct !== undefined) setScannerMaxGap(String(scan.max_gap_up_pct))
  }, [yamlQuery.data])

  const handleRuntimeSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    const portNum = Number(apiPort)
    if (!Number.isInteger(portNum) || portNum < 1024 || portNum > 65535) {
      showToast.error('Control API port must be a number between 1024 and 65535.')
      return
    }
    const payload: RuntimeConfigUpdate = {
      connection_mode: connectionMode,
      engine_dir: engineDir.trim(),
      external_url: externalUrl.trim(),
      execution_mode: executionMode,
      api_host: apiHost,
      api_port: portNum,
      openalgo_host: openalgoHost.trim(),
      use_openalgo_session_key: useSessionKey,
      log_level: logLevel,
      telegram_enabled: telegramEnabled,
      telegram_allowed_chat_ids: telegramAllowedIds.trim(),
      telegram_default_chat_id: telegramDefaultId.trim(),
      slm_enabled: slmEnabled,
      ollama_host: ollamaHost.trim(),
      slm_model: slmModel.trim(),
    }
    if (engineApiToken.trim()) {
      payload.engine_api_token = engineApiToken.trim()
    }
    if (openalgoApiKey.trim()) {
      payload.openalgo_api_key = openalgoApiKey.trim()
    }
    if (telegramToken.trim()) {
      payload.telegram_bot_token = telegramToken.trim()
    }
    await onSaveRuntime(payload)
    setEngineApiToken('')
    setOpenalgoApiKey('')
    setTelegramToken('')
  }

  const handleSaveQuickYaml = async (e: React.FormEvent) => {
    e.preventDefault()
    await onSaveYaml({
      patch: {
        risk: {
          max_daily_loss: Number(maxDailyLoss) || 15000,
          max_trades_per_day: Number(maxTradesPerDay) || 12,
          max_concurrent_positions: Number(maxConcurrent) || 3,
          max_loss_per_trade: Number(maxLossPerTrade) || 4000,
          cooldown_seconds: Number(cooldownSeconds) || 180,
        },
        service: {
          poll_interval_seconds: Number(pollInterval) || 30,
          active_start: activeStart.trim() || '09:00',
          active_end: activeEnd.trim() || '16:00',
          intraday_square_off_time: misSquareOff.trim() || '15:10',
        },
        premarket_scanner: {
          enabled: scannerEnabled,
          min_order_value_cr: Number(scannerMinOrderCr) || 25,
          max_gap_up_pct: Number(scannerMaxGap) || 6.5,
        },
      },
    })
    void yamlQuery.refetch()
  }

  const handleSaveRawYaml = async () => {
    await onSaveYaml({ raw_yaml: rawYaml })
    void yamlQuery.refetch()
  }

  if (isLoading) {
    return <div className="h-64 rounded-md bg-muted animate-pulse" />
  }

  return (
    <div className="space-y-6">
      {/* Runtime & Process Launcher Configuration */}
      <Card>
        <CardHeader>
          <CardTitle className="text-base flex items-center gap-2">
            <Settings className="h-4 w-4" />
            Runtime & Process Configuration
          </CardTitle>
          <CardDescription>
            Configure how OpenAlgo launches and connects to TradingEngine. Settings are stored
            locally in <span className="font-mono text-xs">db/trading_engine_config.json</span>.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={handleRuntimeSubmit} className="space-y-5">
            <div className="grid gap-4 md:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="te-cfg-mode">Connection Mode</Label>
                <Select
                  value={connectionMode}
                  onValueChange={(v) => setConnectionMode(v as 'managed' | 'external')}
                >
                  <SelectTrigger id="te-cfg-mode">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="managed">Managed by OpenAlgo (Start / Stop here)</SelectItem>
                    <SelectItem value="external">External Engine URL (Docker / Remote)</SelectItem>
                  </SelectContent>
                </Select>
              </div>

              <div className="space-y-2">
                <Label htmlFor="te-cfg-exec">Default Execution Mode</Label>
                <Select
                  value={executionMode}
                  onValueChange={(v) => setExecutionMode(v as 'dry_run' | 'live')}
                >
                  <SelectTrigger id="te-cfg-exec">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="dry_run">Dry Run (No Orders)</SelectItem>
                    <SelectItem value="live">Live Execution</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>

            {connectionMode === 'managed' ? (
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <Label htmlFor="te-cfg-dir">TradingEngine Repository Path</Label>
                  {runtimeConfig?.engine_dir_valid ? (
                    <Badge variant="secondary" className="gap-1 text-[11px]">
                      <CheckCircle2 className="h-3 w-3 text-emerald-600" />
                      Valid directory
                    </Badge>
                  ) : (
                    <Badge variant="destructive" className="gap-1 text-[11px]">
                      <XCircle className="h-3 w-3" />
                      Not verified
                    </Badge>
                  )}
                </div>
                <Input
                  id="te-cfg-dir"
                  className="font-mono text-xs"
                  placeholder="/path/to/TradingEngine"
                  value={engineDir}
                  onChange={(e) => setEngineDir(e.target.value)}
                />
                {runtimeConfig?.python_executable && (
                  <p className="text-[11px] text-muted-foreground">
                    Python runner:{' '}
                    <span className="font-mono">{runtimeConfig.python_executable}</span>
                  </p>
                )}
              </div>
            ) : (
              <div className="space-y-2">
                <Label htmlFor="te-cfg-ext-url">External TradingEngine Control URL</Label>
                <Input
                  id="te-cfg-ext-url"
                  className="font-mono text-xs"
                  placeholder="http://127.0.0.1:8787"
                  value={externalUrl}
                  onChange={(e) => setExternalUrl(e.target.value)}
                />
              </div>
            )}

            <div className="grid gap-4 md:grid-cols-3">
              <div className="space-y-2">
                <Label htmlFor="te-cfg-host">Control API Bind Host</Label>
                <Select value={apiHost} onValueChange={setApiHost}>
                  <SelectTrigger id="te-cfg-host">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="127.0.0.1">127.0.0.1 (Local only)</SelectItem>
                    <SelectItem value="0.0.0.0">0.0.0.0 (All interfaces)</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-2">
                <Label htmlFor="te-cfg-port">Control API Port</Label>
                <Input
                  id="te-cfg-port"
                  type="number"
                  min={1024}
                  max={65535}
                  value={apiPort}
                  onChange={(e) => setApiPort(e.target.value)}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="te-cfg-loglevel">Log Level</Label>
                <Select
                  value={logLevel}
                  onValueChange={(v) => setLogLevel(v as 'DEBUG' | 'INFO' | 'WARNING' | 'ERROR')}
                >
                  <SelectTrigger id="te-cfg-loglevel">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="DEBUG">DEBUG</SelectItem>
                    <SelectItem value="INFO">INFO</SelectItem>
                    <SelectItem value="WARNING">WARNING</SelectItem>
                    <SelectItem value="ERROR">ERROR</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>

            <div className="grid gap-4 md:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="te-cfg-oa-host">OpenAlgo Host (for TradingEngine orders)</Label>
                <Input
                  id="te-cfg-oa-host"
                  className="font-mono text-xs"
                  value={openalgoHost}
                  onChange={(e) => setOpenalgoHost(e.target.value)}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="te-cfg-token">
                  Shared Engine API Token{' '}
                  {runtimeConfig?.has_engine_api_token && (
                    <span className="text-xs font-normal text-muted-foreground">(Saved)</span>
                  )}
                </Label>
                <Input
                  id="te-cfg-token"
                  type="password"
                  placeholder="Leave blank to keep existing token"
                  value={engineApiToken}
                  onChange={(e) => setEngineApiToken(e.target.value)}
                />
              </div>
            </div>

            <div className="rounded-md border p-3.5 space-y-3">
              <div className="flex items-center justify-between gap-2">
                <div>
                  <Label htmlFor="te-cfg-session-key" className="text-sm font-medium">
                    Use current OpenAlgo account API key automatically
                  </Label>
                  <p className="text-xs text-muted-foreground">
                    Automatically passes your signed-in OpenAlgo API key into managed TradingEngine
                    processes on start.
                  </p>
                </div>
                <Switch
                  id="te-cfg-session-key"
                  checked={useSessionKey}
                  onCheckedChange={setUseSessionKey}
                />
              </div>

              {!useSessionKey && (
                <div className="space-y-2 pt-2 border-t">
                  <Label htmlFor="te-cfg-oa-key">
                    Manual OpenAlgo API Key{' '}
                    {runtimeConfig?.has_openalgo_api_key && (
                      <span className="text-xs font-normal text-muted-foreground">(Saved)</span>
                    )}
                  </Label>
                  <Input
                    id="te-cfg-oa-key"
                    type="password"
                    placeholder="Leave blank to keep saved key"
                    value={openalgoApiKey}
                    onChange={(e) => setOpenalgoApiKey(e.target.value)}
                  />
                </div>
              )}
            </div>

            {/* Optional Telegram & SLM */}
            <div className="grid gap-4 md:grid-cols-2">
              <div className="rounded-md border p-3.5 space-y-3">
                <div className="flex items-center justify-between">
                  <div>
                    <Label htmlFor="te-cfg-tg" className="text-sm font-medium">
                      Enable Engine Telegram Bot
                    </Label>
                    <p className="text-xs text-muted-foreground">
                      Optional: keep Telegram alerts/commands active alongside this UI.
                    </p>
                  </div>
                  <Switch
                    id="te-cfg-tg"
                    checked={telegramEnabled}
                    onCheckedChange={setTelegramEnabled}
                  />
                </div>
                {telegramEnabled && (
                  <div className="space-y-2 pt-2 border-t">
                    <Input
                      type="password"
                      placeholder={
                        runtimeConfig?.has_telegram_bot_token
                          ? 'Bot token saved (leave blank to keep)'
                          : 'Telegram Bot Token'
                      }
                      value={telegramToken}
                      onChange={(e) => setTelegramToken(e.target.value)}
                    />
                    <Input
                      placeholder="Allowed Chat IDs (comma-separated)"
                      value={telegramAllowedIds}
                      onChange={(e) => setTelegramAllowedIds(e.target.value)}
                    />
                    <Input
                      placeholder="Default Chat ID for alerts"
                      value={telegramDefaultId}
                      onChange={(e) => setTelegramDefaultId(e.target.value)}
                    />
                  </div>
                )}
              </div>

              <div className="rounded-md border p-3.5 space-y-3">
                <div className="flex items-center justify-between">
                  <div>
                    <Label htmlFor="te-cfg-slm" className="text-sm font-medium">
                      Enable Local SLM Assistant (Ollama)
                    </Label>
                    <p className="text-xs text-muted-foreground">
                      Optional local language model for natural-language commands.
                    </p>
                  </div>
                  <Switch id="te-cfg-slm" checked={slmEnabled} onCheckedChange={setSlmEnabled} />
                </div>
                {slmEnabled && (
                  <div className="space-y-2 pt-2 border-t">
                    <Input
                      placeholder="Ollama URL (e.g. http://localhost:11434)"
                      value={ollamaHost}
                      onChange={(e) => setOllamaHost(e.target.value)}
                    />
                    <Input
                      placeholder="Model (e.g. qwen2.5:1.5b)"
                      value={slmModel}
                      onChange={(e) => setSlmModel(e.target.value)}
                    />
                  </div>
                )}
              </div>
            </div>

            <div className="flex justify-end">
              <Button type="submit" disabled={busyKey !== null}>
                {busyKey === 'save-runtime' ? (
                  <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                ) : (
                  <Save className="mr-2 h-4 w-4" />
                )}
                Save Runtime Settings
              </Button>
            </div>
          </form>
        </CardContent>
      </Card>

      {/* TradingEngine config/settings.yaml Editor */}
      {runtimeConfig?.engine_dir_valid && (
        <Card>
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <CardTitle className="text-base flex items-center gap-2">
                  <FileCode2 className="h-4 w-4" />
                  Engine Strategy & Risk Configuration (settings.yaml)
                </CardTitle>
                <CardDescription className="text-xs mt-1">
                  {yamlQuery.data?.path ? (
                    <span className="font-mono">{yamlQuery.data.path}</span>
                  ) : (
                    'Edit risk caps, market schedule, scanner filters, or the full YAML file.'
                  )}
                </CardDescription>
              </div>
              <Button
                size="sm"
                variant="outline"
                onClick={() => void yamlQuery.refetch()}
                disabled={yamlQuery.isFetching}
              >
                <RefreshCw
                  className={`mr-1.5 h-3.5 w-3.5 ${yamlQuery.isFetching ? 'animate-spin' : ''}`}
                />
                Reload
              </Button>
            </div>
          </CardHeader>
          <CardContent>
            <Tabs value={yamlMode} onValueChange={(v) => setYamlMode(v as 'quick' | 'raw')}>
              <TabsList className="mb-4">
                <TabsTrigger value="quick">Quick Risk & Schedule Form</TabsTrigger>
                <TabsTrigger value="raw">Raw settings.yaml Editor</TabsTrigger>
              </TabsList>

              <TabsContent value="quick">
                <form onSubmit={handleSaveQuickYaml} className="space-y-4">
                  <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
                    <div className="space-y-1.5">
                      <Label htmlFor="te-y-loss">Max Daily Loss (INR)</Label>
                      <Input
                        id="te-y-loss"
                        type="number"
                        value={maxDailyLoss}
                        onChange={(e) => setMaxDailyLoss(e.target.value)}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor="te-y-tloss">Max Loss per Trade (INR)</Label>
                      <Input
                        id="te-y-tloss"
                        type="number"
                        value={maxLossPerTrade}
                        onChange={(e) => setMaxLossPerTrade(e.target.value)}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor="te-y-conc">Max Concurrent Positions</Label>
                      <Input
                        id="te-y-conc"
                        type="number"
                        value={maxConcurrent}
                        onChange={(e) => setMaxConcurrent(e.target.value)}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor="te-y-trades">Max Trades / Day</Label>
                      <Input
                        id="te-y-trades"
                        type="number"
                        value={maxTradesPerDay}
                        onChange={(e) => setMaxTradesPerDay(e.target.value)}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor="te-y-cool">Cooldown (seconds)</Label>
                      <Input
                        id="te-y-cool"
                        type="number"
                        value={cooldownSeconds}
                        onChange={(e) => setCooldownSeconds(e.target.value)}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor="te-y-poll">Poll Interval (seconds)</Label>
                      <Input
                        id="te-y-poll"
                        type="number"
                        value={pollInterval}
                        onChange={(e) => setPollInterval(e.target.value)}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor="te-y-start">Active Window Start (IST)</Label>
                      <Input
                        id="te-y-start"
                        value={activeStart}
                        onChange={(e) => setActiveStart(e.target.value)}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor="te-y-end">Active Window End (IST)</Label>
                      <Input
                        id="te-y-end"
                        value={activeEnd}
                        onChange={(e) => setActiveEnd(e.target.value)}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor="te-y-sq">MIS Auto Square-Off (IST)</Label>
                      <Input
                        id="te-y-sq"
                        value={misSquareOff}
                        onChange={(e) => setMisSquareOff(e.target.value)}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor="te-y-cr">Scanner Min Order Value (Cr)</Label>
                      <Input
                        id="te-y-cr"
                        type="number"
                        step="1"
                        value={scannerMinOrderCr}
                        onChange={(e) => setScannerMinOrderCr(e.target.value)}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor="te-y-gap">News Max Gap-Up (%)</Label>
                      <Input
                        id="te-y-gap"
                        type="number"
                        step="0.1"
                        value={scannerMaxGap}
                        onChange={(e) => setScannerMaxGap(e.target.value)}
                      />
                    </div>
                    <div className="flex items-center justify-between rounded-md border px-3 py-2 self-end">
                      <Label htmlFor="te-y-scan-on" className="text-sm">
                        Pre-Market Scanner
                      </Label>
                      <Switch
                        id="te-y-scan-on"
                        checked={scannerEnabled}
                        onCheckedChange={setScannerEnabled}
                      />
                    </div>
                  </div>
                  <div className="flex justify-end">
                    <Button type="submit" disabled={busyKey !== null}>
                      {busyKey === 'save-yaml' ? (
                        <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                      ) : (
                        <Save className="mr-2 h-4 w-4" />
                      )}
                      Save Risk & Schedule Settings
                    </Button>
                  </div>
                </form>
              </TabsContent>

              <TabsContent value="raw" className="space-y-3">
                <Textarea
                  className="font-mono text-xs min-h-[380px]"
                  value={rawYaml}
                  onChange={(e) => setRawYaml(e.target.value)}
                  spellCheck={false}
                />
                <div className="flex items-center justify-between gap-2">
                  <p className="text-xs text-muted-foreground">
                    Validated with YAML parser before saving. Restart the Trading Engine Service to
                    apply edits.
                  </p>
                  <Button
                    type="button"
                    disabled={busyKey !== null || !rawYaml.trim()}
                    onClick={() => void handleSaveRawYaml()}
                  >
                    {busyKey === 'save-yaml' ? (
                      <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                    ) : (
                      <Save className="mr-2 h-4 w-4" />
                    )}
                    Save settings.yaml
                  </Button>
                </div>
              </TabsContent>
            </Tabs>
          </CardContent>
        </Card>
      )}
    </div>
  )
}

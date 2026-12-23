import { Loader2 } from 'lucide-react'
import { useEffect, useState } from 'react'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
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
import type {
  EngineStrategy,
  StartTaskPayload,
  StrategyCatalogItem,
  TakeoverTaskPayload,
  TradingEngineConfig,
} from '@/types/trading-engine'
import { showToast } from '@/utils/toast'

const FALLBACK_TASK_STRATEGIES = [
  { key: 'ema_crossover', label: 'EMA 9/21 Crossover' },
  { key: 'swing_momentum', label: 'Swing Momentum (D + 1h)' },
]

interface StartTaskDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  onSubmit: (symbol: string, payload: StartTaskPayload) => Promise<void>
  isSubmitting: boolean
  config?: TradingEngineConfig
  strategies?: StrategyCatalogItem[]
  initialSymbol?: string
}

export function StartTaskDialog({
  open,
  onOpenChange,
  onSubmit,
  isSubmitting,
  config,
  strategies,
  initialSymbol = '',
}: StartTaskDialogProps) {
  const [symbol, setSymbol] = useState(initialSymbol)
  const [strategy, setStrategy] = useState<EngineStrategy>('ema_crossover')
  const [product, setProduct] = useState<'CNC' | 'MIS'>('CNC')
  const [interval, setInterval] = useState<string>('AUTO')
  const [autoTakeover, setAutoTakeover] = useState(true)
  const [tolerancePct, setTolerancePct] = useState('')

  useEffect(() => {
    if (open) {
      setSymbol(initialSymbol)
      setStrategy('ema_crossover')
      setProduct('CNC')
      setInterval('AUTO')
      setAutoTakeover(true)
      setTolerancePct('')
    }
  }, [open, initialSymbol])

  const isSwing = strategy === 'swing_momentum'
  const effectiveProduct: 'CNC' | 'MIS' = isSwing ? 'CNC' : product

  const handleStrategyChange = (next: EngineStrategy) => {
    setStrategy(next)
    if (next === 'swing_momentum') {
      setProduct('CNC')
      setInterval('AUTO')
    }
  }

  const handleProductChange = (next: 'CNC' | 'MIS') => {
    setProduct(next)
    if (next === 'MIS' && (interval === 'AUTO' || !['5m', '15m', '30m'].includes(interval))) {
      setInterval('15m')
    }
  }

  const normalizedSym = symbol.trim().toUpperCase()
  const calibratedTf =
    normalizedSym && config?.cnc_interval_map?.[normalizedSym]
      ? config.cnc_interval_map[normalizedSym]
      : config?.default_cnc_interval || '1h'

  const handleConfirm = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!normalizedSym) {
      showToast.error('Enter an NSE symbol, for example BHARTIARTL.')
      return
    }
    const tolNum = tolerancePct.trim() ? Number(tolerancePct) : null
    if (tolNum !== null && (Number.isNaN(tolNum) || tolNum <= 0)) {
      showToast.error('Tolerance percentage must be a positive number.')
      return
    }
    if (effectiveProduct === 'MIS' && !['5m', '15m', '30m'].includes(interval)) {
      showToast.error('Choose an intraday interval (5m, 15m, or 30m) for MIS tasks.')
      return
    }

    await onSubmit(normalizedSym, {
      strategy,
      product: effectiveProduct,
      interval: interval === 'AUTO' ? null : interval,
      auto_takeover: autoTakeover,
      tolerance_pct: tolNum,
    })
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md">
        <form onSubmit={handleConfirm}>
          <DialogHeader>
            <DialogTitle>Start Monitoring Task</DialogTitle>
            <DialogDescription>
              Start a CNC delivery, Swing Momentum, or MIS intraday task on the Trading Engine.
            </DialogDescription>
          </DialogHeader>

          <div className="grid gap-4 py-4">
            <div className="grid gap-2">
              <Label htmlFor="te-start-symbol">NSE Symbol</Label>
              <Input
                id="te-start-symbol"
                placeholder="e.g. BHARTIARTL, RELIANCE, HAL"
                value={symbol}
                onChange={(e) => setSymbol(e.target.value.toUpperCase())}
                autoComplete="off"
                required
              />
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div className="grid gap-2">
                <Label htmlFor="te-start-strategy">Strategy</Label>
                <Select
                  value={strategy}
                  onValueChange={(v) => handleStrategyChange(v as EngineStrategy)}
                >
                  <SelectTrigger id="te-start-strategy">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {(strategies && strategies.length > 0
                      ? strategies.filter((s) => s.supports_tasks && s.valid)
                      : FALLBACK_TASK_STRATEGIES
                    ).map((s) => (
                      <SelectItem key={s.key} value={s.key}>
                        {s.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>

              <div className="grid gap-2">
                <Label htmlFor="te-start-product">Product</Label>
                <Select
                  value={effectiveProduct}
                  onValueChange={(v) => handleProductChange(v as 'CNC' | 'MIS')}
                  disabled={isSwing}
                >
                  <SelectTrigger id="te-start-product">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="CNC">CNC (Delivery)</SelectItem>
                    <SelectItem value="MIS">MIS (Intraday)</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div className="grid gap-2">
                <Label htmlFor="te-start-interval">Candle Interval</Label>
                <Select value={interval} onValueChange={setInterval}>
                  <SelectTrigger id="te-start-interval">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {effectiveProduct === 'CNC' && (
                      <SelectItem value="AUTO">
                        {isSwing ? 'Default (1h entry)' : `Calibrated (${calibratedTf})`}
                      </SelectItem>
                    )}
                    <SelectItem value="5m">5m</SelectItem>
                    <SelectItem value="15m">15m</SelectItem>
                    <SelectItem value="30m">30m</SelectItem>
                    {effectiveProduct === 'CNC' && <SelectItem value="1h">1h</SelectItem>}
                    {effectiveProduct === 'CNC' && <SelectItem value="D">Daily (D)</SelectItem>}
                  </SelectContent>
                </Select>
              </div>

              <div className="grid gap-2">
                <Label htmlFor="te-start-tol">Catch-up Tolerance % (optional)</Label>
                <Input
                  id="te-start-tol"
                  type="number"
                  step="0.1"
                  min="0.1"
                  placeholder="Default"
                  value={tolerancePct}
                  onChange={(e) => setTolerancePct(e.target.value)}
                />
              </div>
            </div>

            <div className="flex items-center justify-between rounded-md border p-3">
              <div className="space-y-0.5 pr-3">
                <Label htmlFor="te-start-takeover" className="text-sm font-medium">
                  Auto-takeover broker position
                </Label>
                <p className="text-xs text-muted-foreground">
                  Import an existing OpenAlgo holding or position for this symbol instead of opening
                  a duplicate trade.
                </p>
              </div>
              <Switch
                id="te-start-takeover"
                checked={autoTakeover}
                onCheckedChange={setAutoTakeover}
              />
            </div>

            {effectiveProduct === 'MIS' && (
              <p className="text-xs text-muted-foreground rounded-md bg-muted/50 p-2.5">
                MIS entries run {config?.session.intraday_entry_start || '09:25'} to{' '}
                {config?.session.intraday_entry_cutoff || '14:45'} IST with automatic square-off at{' '}
                {config?.session.intraday_square_off || '15:10'} IST.
              </p>
            )}
          </div>

          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={isSubmitting}>
              {isSubmitting && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
              Start Task
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

interface TakeoverDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  onSubmit: (symbol: string, payload: TakeoverTaskPayload) => Promise<void>
  isSubmitting: boolean
  strategies?: StrategyCatalogItem[]
}

export function TakeoverDialog({
  open,
  onOpenChange,
  onSubmit,
  isSubmitting,
  strategies,
}: TakeoverDialogProps) {
  const [symbol, setSymbol] = useState('')
  const [strategy, setStrategy] = useState<EngineStrategy>('ema_crossover')
  const [product, setProduct] = useState<'AUTO' | 'CNC' | 'MIS'>('AUTO')
  const [interval, setInterval] = useState<string>('AUTO')
  const [manualOverride, setManualOverride] = useState(false)
  const [side, setSide] = useState<'LONG' | 'SHORT'>('LONG')
  const [quantity, setQuantity] = useState('')
  const [averagePrice, setAveragePrice] = useState('')

  useEffect(() => {
    if (open) {
      setSymbol('')
      setStrategy('ema_crossover')
      setProduct('AUTO')
      setInterval('AUTO')
      setManualOverride(false)
      setSide('LONG')
      setQuantity('')
      setAveragePrice('')
    }
  }, [open])

  const isSwing = strategy === 'swing_momentum'
  const effectiveProduct = isSwing ? 'CNC' : product

  const handleConfirm = async (e: React.FormEvent) => {
    e.preventDefault()
    const sym = symbol.trim().toUpperCase()
    if (!sym) {
      showToast.error('Enter the NSE symbol of the position to take over.')
      return
    }
    if (effectiveProduct === 'MIS' && !['5m', '15m', '30m'].includes(interval)) {
      showToast.error('Choose an intraday interval (5m, 15m, or 30m) for MIS takeover.')
      return
    }

    let qtyNum: number | null = null
    let priceNum: number | null = null
    if (manualOverride) {
      qtyNum = Number(quantity)
      priceNum = Number(averagePrice)
      if (!Number.isInteger(qtyNum) || qtyNum <= 0) {
        showToast.error('Quantity must be a positive whole number.')
        return
      }
      if (Number.isNaN(priceNum) || priceNum <= 0) {
        showToast.error('Average entry price must be a positive number.')
        return
      }
    }

    await onSubmit(sym, {
      strategy,
      product: effectiveProduct === 'AUTO' ? null : effectiveProduct,
      interval: interval === 'AUTO' ? null : interval,
      quantity: qtyNum,
      average_price: priceNum,
      side: manualOverride ? side : undefined,
    })
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md">
        <form onSubmit={handleConfirm}>
          <DialogHeader>
            <DialogTitle>Take Over Broker Position</DialogTitle>
            <DialogDescription>
              Hand an existing manual CNC or MIS position to the Trading Engine so it manages stops,
              trailing and exits.
            </DialogDescription>
          </DialogHeader>

          <div className="grid gap-4 py-4">
            <div className="grid gap-2">
              <Label htmlFor="te-to-symbol">NSE Symbol</Label>
              <Input
                id="te-to-symbol"
                placeholder="e.g. RELIANCE"
                value={symbol}
                onChange={(e) => setSymbol(e.target.value.toUpperCase())}
                autoComplete="off"
                required
              />
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div className="grid gap-2">
                <Label htmlFor="te-to-strategy">Strategy</Label>
                <Select
                  value={strategy}
                  onValueChange={(v) => {
                    const next = v as EngineStrategy
                    setStrategy(next)
                    if (next === 'swing_momentum') {
                      setProduct('CNC')
                    }
                  }}
                >
                  <SelectTrigger id="te-to-strategy">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {(strategies && strategies.length > 0
                      ? strategies.filter((s) => s.supports_tasks && s.valid)
                      : FALLBACK_TASK_STRATEGIES
                    ).map((s) => (
                      <SelectItem key={s.key} value={s.key}>
                        {s.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>

              <div className="grid gap-2">
                <Label htmlFor="te-to-product">Product</Label>
                <Select
                  value={effectiveProduct}
                  onValueChange={(v) => {
                    const next = v as 'AUTO' | 'CNC' | 'MIS'
                    setProduct(next)
                    if (next === 'MIS' && interval === 'AUTO') {
                      setInterval('15m')
                    }
                  }}
                  disabled={isSwing}
                >
                  <SelectTrigger id="te-to-product">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="AUTO">Auto-detect from Broker</SelectItem>
                    <SelectItem value="CNC">CNC (Delivery)</SelectItem>
                    <SelectItem value="MIS">MIS (Intraday)</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>

            <div className="grid gap-2">
              <Label htmlFor="te-to-interval">Interval</Label>
              <Select value={interval} onValueChange={setInterval}>
                <SelectTrigger id="te-to-interval">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {effectiveProduct !== 'MIS' && (
                    <SelectItem value="AUTO">Auto (Calibrated CNC)</SelectItem>
                  )}
                  <SelectItem value="5m">5m</SelectItem>
                  <SelectItem value="15m">15m</SelectItem>
                  <SelectItem value="30m">30m</SelectItem>
                  {effectiveProduct !== 'MIS' && <SelectItem value="1h">1h</SelectItem>}
                </SelectContent>
              </Select>
            </div>

            <div className="flex items-center justify-between rounded-md border p-3">
              <div className="space-y-0.5 pr-3">
                <Label htmlFor="te-to-manual" className="text-sm font-medium">
                  Specify quantity and price manually
                </Label>
                <p className="text-xs text-muted-foreground">
                  Leave off to read quantity and average price from OpenAlgo positions or holdings.
                </p>
              </div>
              <Switch
                id="te-to-manual"
                checked={manualOverride}
                onCheckedChange={setManualOverride}
              />
            </div>

            {manualOverride && (
              <div className="grid grid-cols-3 gap-3">
                <div className="grid gap-2">
                  <Label htmlFor="te-to-side">Side</Label>
                  <Select value={side} onValueChange={(v) => setSide(v as 'LONG' | 'SHORT')}>
                    <SelectTrigger id="te-to-side">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="LONG">LONG</SelectItem>
                      <SelectItem value="SHORT">SHORT</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
                <div className="grid gap-2">
                  <Label htmlFor="te-to-qty">Quantity</Label>
                  <Input
                    id="te-to-qty"
                    type="number"
                    min="1"
                    step="1"
                    value={quantity}
                    onChange={(e) => setQuantity(e.target.value)}
                    required
                  />
                </div>
                <div className="grid gap-2">
                  <Label htmlFor="te-to-price">Avg Price</Label>
                  <Input
                    id="te-to-price"
                    type="number"
                    min="0.05"
                    step="0.05"
                    value={averagePrice}
                    onChange={(e) => setAveragePrice(e.target.value)}
                    required
                  />
                </div>
              </div>
            )}
          </div>

          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={isSubmitting}>
              {isSubmitting && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
              Take Over
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

interface ExitPositionDialogProps {
  symbol: string | null
  onClose: () => void
  onConfirm: (symbol: string) => Promise<void>
  isSubmitting: boolean
}

export function ExitPositionDialog({
  symbol,
  onClose,
  onConfirm,
  isSubmitting,
}: ExitPositionDialogProps) {
  return (
    <AlertDialog open={Boolean(symbol)} onOpenChange={(open) => !open && onClose()}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Market-Exit {symbol}?</AlertDialogTitle>
          <AlertDialogDescription>
            This sends an immediate MARKET exit order (target position size 0) through the Trading
            Engine for {symbol} and stops its task. If you want the engine to keep managing the open
            trade until its strategy exit triggers, use Stop instead.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel disabled={isSubmitting}>Cancel</AlertDialogCancel>
          <AlertDialogAction
            className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
            disabled={isSubmitting}
            onClick={(e) => {
              e.preventDefault()
              if (symbol) {
                void onConfirm(symbol)
              }
            }}
          >
            {isSubmitting && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
            Exit Position Now
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}

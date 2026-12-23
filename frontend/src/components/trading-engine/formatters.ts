export function formatInr(value: number | null | undefined, signed = false): string {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '-'
  }
  const absFormatted = new Intl.NumberFormat('en-IN', {
    style: 'currency',
    currency: 'INR',
    maximumFractionDigits: 2,
    minimumFractionDigits: 2,
  }).format(Math.abs(value))
  if (value < 0) {
    return `-${absFormatted}`
  }
  if (signed && value > 0) {
    return `+${absFormatted}`
  }
  return absFormatted
}

export function formatPrice(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value) || value <= 0) {
    return '-'
  }
  return new Intl.NumberFormat('en-IN', {
    maximumFractionDigits: 2,
    minimumFractionDigits: 2,
  }).format(value)
}

export function formatTimeShort(iso: string | null | undefined): string {
  if (!iso) return 'Never'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString('en-IN', {
    day: '2-digit',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

export function formatStrategyLabel(name: string): string {
  switch (name) {
    case 'ema_crossover':
      return 'EMA 9/21'
    case 'swing_momentum':
      return 'Swing Momentum'
    case 'basket_momentum':
      return 'Basket Momentum'
    case 'vwap_breakout':
      return 'VWAP Breakout'
    case 'liquidity_sweep':
      return 'Liquidity Sweep'
    default:
      return name
  }
}

export function formatModeLabel(mode: string | undefined): string {
  if (!mode) return 'Unknown'
  if (mode.toUpperCase() === 'DRY_RUN') return 'Dry Run (No Orders)'
  if (mode.toUpperCase() === 'LIVE') return 'Live Execution'
  return mode
}

export function pnlClass(value: number | null | undefined): string {
  if (value === null || value === undefined || value === 0) {
    return 'text-muted-foreground'
  }
  return value > 0 ? 'text-emerald-600 dark:text-emerald-400' : 'text-red-600 dark:text-red-400'
}

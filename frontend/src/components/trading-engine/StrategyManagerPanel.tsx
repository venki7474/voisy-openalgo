import { useQuery } from '@tanstack/react-query'
import {
  AlertTriangle,
  CheckCircle2,
  Code2,
  Copy,
  FileCode2,
  Loader2,
  Plus,
  Save,
  ShieldCheck,
  Trash2,
} from 'lucide-react'
import { useEffect, useState } from 'react'
import { tradingEngineApi } from '@/api/trading-engine'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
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
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { PythonEditor } from '@/components/ui/python-editor'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import type {
  StrategyCatalogItem,
  StrategyTemplate,
  StrategyValidationResult,
} from '@/types/trading-engine'
import { showToast } from '@/utils/toast'

interface StrategyManagerPanelProps {
  strategies: StrategyCatalogItem[]
  isLoading: boolean
  busyKey: string | null
  onCreateStrategy: (payload: {
    name: string
    code: string
    symbols?: string
    product?: 'CNC' | 'MIS'
    quantity?: number
    enabled?: boolean
    register_in_yaml?: boolean
  }) => Promise<boolean>
  onUpdateStrategy: (
    filename: string,
    payload: { code?: string; enabled?: boolean }
  ) => Promise<boolean>
  onDeleteStrategy: (filename: string) => Promise<boolean>
}

export function StrategyManagerPanel({
  strategies,
  isLoading,
  busyKey,
  onCreateStrategy,
  onUpdateStrategy,
  onDeleteStrategy,
}: StrategyManagerPanelProps) {
  const [mode, setMode] = useState<'view' | 'create'>('view')
  const [selectedFile, setSelectedFile] = useState<string>('ema_crossover.py')
  const [deleteTarget, setDeleteTarget] = useState<StrategyCatalogItem | null>(null)

  // Editor state (shared for create & custom edit)
  const [editorCode, setEditorCode] = useState('')
  const [editEnabled, setEditEnabled] = useState(true)
  const [validation, setValidation] = useState<StrategyValidationResult | null>(null)
  const [isValidating, setIsValidating] = useState(false)

  // Create form fields
  const [newName, setNewName] = useState('')
  const [newSymbols, setNewSymbols] = useState('RELIANCE, HDFCBANK')
  const [newProduct, setNewProduct] = useState<'CNC' | 'MIS'>('MIS')
  const [newQuantity, setNewQuantity] = useState('10')
  const [registerInYaml, setRegisterInYaml] = useState(true)

  const templatesQuery = useQuery({
    queryKey: ['trading-engine', 'strategy-templates'],
    queryFn: tradingEngineApi.getStrategyTemplates,
    staleTime: 300_000,
  })

  const sourceQuery = useQuery({
    queryKey: ['trading-engine', 'strategy-source', selectedFile],
    queryFn: () => tradingEngineApi.getStrategySource(selectedFile),
    enabled: mode === 'view' && Boolean(selectedFile),
  })

  useEffect(() => {
    if (strategies.length > 0 && !strategies.some((s) => s.filename === selectedFile)) {
      setSelectedFile(strategies[0].filename)
    }
  }, [strategies, selectedFile])

  useEffect(() => {
    if (mode === 'view' && sourceQuery.data) {
      setEditorCode(sourceQuery.data.code)
      const cfgEnabled = sourceQuery.data.config?.enabled
      setEditEnabled(cfgEnabled === undefined ? !sourceQuery.data.builtin : Boolean(cfgEnabled))
      setValidation(null)
    }
  }, [mode, sourceQuery.data])

  const templates = templatesQuery.data?.templates || []
  const selectedItem = strategies.find((s) => s.filename === selectedFile)

  const applyTemplate = (tpl: StrategyTemplate) => {
    setNewName(tpl.default_key)
    setNewProduct(tpl.default_product)
    setEditorCode(tpl.code)
    setValidation(null)
  }

  const handleStartCreate = (tpl?: StrategyTemplate) => {
    setMode('create')
    setValidation(null)
    const chosen = tpl || templates[0]
    if (chosen) {
      applyTemplate(chosen)
    } else {
      setNewName('my_strategy')
      setEditorCode('')
    }
  }

  const handleCloneCurrent = () => {
    if (!sourceQuery.data) return
    const baseKey = `${sourceQuery.data.key}_custom`
    setMode('create')
    setNewName(baseKey)
    setNewProduct('MIS')
    setEditorCode(
      sourceQuery.data.code.replace(
        new RegExp(`STRATEGY_NAME\\s*=\\s*["']${sourceQuery.data.key}["']`),
        `STRATEGY_NAME = "${baseKey}"`
      )
    )
    setValidation(null)
  }

  const handleValidate = async () => {
    setIsValidating(true)
    try {
      const res = await tradingEngineApi.validateStrategy(
        editorCode,
        mode === 'create' ? newName : selectedItem?.key
      )
      setValidation(res)
      if (res.valid) {
        showToast.success(`Valid StrategyBase class: ${res.class_name}`)
      } else {
        showToast.error(res.errors[0] || 'Strategy code has validation errors.')
      }
    } catch (err) {
      showToast.error(err instanceof Error ? err.message : 'Validation failed.')
    } finally {
      setIsValidating(false)
    }
  }

  const handleCreateSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    const cleanedName = newName
      .trim()
      .toLowerCase()
      .replace(/\.py$/, '')
      .replace(/[^a-z0-9_]+/g, '_')
      .replace(/^_+|_+$/g, '')
    if (!cleanedName) {
      showToast.error('Enter a strategy name, for example rsi_mean_reversion.')
      return
    }
    const ok = await onCreateStrategy({
      name: cleanedName,
      code: editorCode,
      symbols: newSymbols,
      product: newProduct,
      quantity: Number(newQuantity) || 10,
      enabled: true,
      register_in_yaml: registerInYaml,
    })
    if (ok) {
      setSelectedFile(`${cleanedName}.py`)
      setMode('view')
      setValidation(null)
    }
  }

  const handleSaveEdit = async () => {
    if (!selectedFile) return
    const ok = await onUpdateStrategy(selectedFile, {
      code: editorCode,
      enabled: editEnabled,
    })
    if (ok) {
      void sourceQuery.refetch()
    }
  }

  const handleConfirmDelete = async () => {
    if (!deleteTarget) return
    const ok = await onDeleteStrategy(deleteTarget.filename)
    if (ok) {
      setDeleteTarget(null)
      setMode('view')
    }
  }

  return (
    <div className="grid gap-6 lg:grid-cols-12">
      {/* Left: Strategy Library Catalog */}
      <Card className="lg:col-span-4 flex flex-col">
        <CardHeader className="pb-3">
          <div className="flex items-center justify-between gap-2">
            <div>
              <CardTitle className="text-base flex items-center gap-2">
                <Code2 className="h-4 w-4" />
                Strategy Library ({strategies.length})
              </CardTitle>
              <CardDescription className="text-xs mt-1">
                Built-in and custom Python strategies in{' '}
                <span className="font-mono">trading_engine/strategies/</span>.
              </CardDescription>
            </div>
            <Button size="sm" onClick={() => handleStartCreate()} disabled={busyKey !== null}>
              <Plus className="mr-1 h-4 w-4" />
              New
            </Button>
          </div>
        </CardHeader>
        <CardContent className="space-y-2 flex-1">
          {isLoading ? (
            <div className="space-y-2">
              {[1, 2, 3, 4].map((k) => (
                <div key={k} className="h-16 rounded-md bg-muted animate-pulse" />
              ))}
            </div>
          ) : (
            strategies.map((item) => {
              const isSelected = mode === 'view' && selectedFile === item.filename
              return (
                <div
                  key={item.filename}
                  className={`rounded-md border p-3 transition-colors cursor-pointer ${
                    isSelected ? 'border-primary bg-primary/5' : 'hover:bg-muted/40'
                  }`}
                  onClick={() => {
                    setSelectedFile(item.filename)
                    setMode('view')
                  }}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-semibold text-sm truncate">{item.label}</span>
                        <Badge
                          variant={item.builtin ? 'secondary' : 'default'}
                          className="text-[10px]"
                        >
                          {item.builtin ? 'Built-in' : 'Custom'}
                        </Badge>
                        {!item.valid && (
                          <Badge variant="destructive" className="text-[10px]">
                            Invalid
                          </Badge>
                        )}
                      </div>
                      <div className="text-[11px] font-mono text-muted-foreground mt-0.5">
                        {item.filename} ({item.key})
                      </div>
                    </div>

                    {!item.builtin && (
                      <Button
                        type="button"
                        size="icon"
                        variant="ghost"
                        className="h-7 w-7 shrink-0 text-muted-foreground hover:text-destructive"
                        aria-label={`Delete ${item.filename}`}
                        onClick={(e) => {
                          e.stopPropagation()
                          setDeleteTarget(item)
                        }}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    )}
                  </div>
                  <p className="text-xs text-muted-foreground mt-1.5 line-clamp-2">
                    {item.description}
                  </p>
                  <div className="flex flex-wrap items-center gap-1.5 mt-2">
                    <Badge variant={item.enabled ? 'outline' : 'secondary'} className="text-[10px]">
                      {item.enabled ? 'Enabled in YAML' : 'Disabled in YAML'}
                    </Badge>
                    {item.products.map((prod) => (
                      <Badge key={prod} variant="outline" className="text-[10px] font-mono">
                        {prod}
                      </Badge>
                    ))}
                  </div>
                </div>
              )
            })
          )}
        </CardContent>
      </Card>

      {/* Right: Create or View/Edit Strategy Code */}
      <Card className="lg:col-span-8 min-w-0 flex flex-col">
        {mode === 'create' ? (
          <form onSubmit={handleCreateSubmit} className="flex-1 flex flex-col gap-6 min-h-0">
            <CardHeader className="pb-3">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div>
                  <CardTitle className="text-base flex items-center gap-2">
                    <FileCode2 className="h-4 w-4" />
                    Add New Trading Strategy
                  </CardTitle>
                  <CardDescription className="text-xs mt-1">
                    Pick a starter template or write a custom StrategyBase subclass. New strategies
                    are automatically discovered by Tasks and the Multi-Strategy Loop.
                  </CardDescription>
                </div>
                <Button type="button" size="sm" variant="ghost" onClick={() => setMode('view')}>
                  Cancel
                </Button>
              </div>
            </CardHeader>

            <CardContent className="flex-1 flex flex-col gap-4 min-h-0">
              {/* Starter Templates */}
              {templates.length > 0 && (
                <div className="space-y-1.5">
                  <Label className="text-xs">Starter Templates</Label>
                  <div className="flex flex-wrap gap-2">
                    {templates.map((tpl) => (
                      <Button
                        key={tpl.id}
                        type="button"
                        size="sm"
                        variant="outline"
                        className="h-8 text-xs"
                        onClick={() => applyTemplate(tpl)}
                      >
                        {tpl.name}
                      </Button>
                    ))}
                  </div>
                </div>
              )}

              <div className="grid gap-3 sm:grid-cols-4">
                <div className="space-y-1.5 sm:col-span-2">
                  <Label htmlFor="te-strat-name">Strategy Name (file & key)</Label>
                  <Input
                    id="te-strat-name"
                    className="font-mono text-xs"
                    placeholder="e.g. rsi_mean_reversion"
                    value={newName}
                    onChange={(e) => setNewName(e.target.value)}
                    required
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="te-strat-prod">Default Product</Label>
                  <Select
                    value={newProduct}
                    onValueChange={(v) => setNewProduct(v as 'CNC' | 'MIS')}
                  >
                    <SelectTrigger id="te-strat-prod">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="MIS">MIS (Intraday)</SelectItem>
                      <SelectItem value="CNC">CNC (Delivery)</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="te-strat-qty">Default Qty</Label>
                  <Input
                    id="te-strat-qty"
                    type="number"
                    min={1}
                    value={newQuantity}
                    onChange={(e) => setNewQuantity(e.target.value)}
                  />
                </div>
              </div>

              <div className="grid gap-3 sm:grid-cols-2 items-center">
                <div className="space-y-1.5">
                  <Label htmlFor="te-strat-syms">Default Symbols (comma-separated)</Label>
                  <Input
                    id="te-strat-syms"
                    placeholder="RELIANCE, HDFCBANK, INFY"
                    value={newSymbols}
                    onChange={(e) => setNewSymbols(e.target.value)}
                  />
                </div>
                <div className="flex items-center justify-between rounded-md border px-3 py-2 self-end">
                  <Label htmlFor="te-strat-yaml" className="text-xs cursor-pointer">
                    Register default section in settings.yaml
                  </Label>
                  <Switch
                    id="te-strat-yaml"
                    checked={registerInYaml}
                    onCheckedChange={setRegisterInYaml}
                  />
                </div>
              </div>

              {validation && (
                <Alert variant={validation.valid ? 'default' : 'destructive'}>
                  {validation.valid ? (
                    <CheckCircle2 className="h-4 w-4" />
                  ) : (
                    <AlertTriangle className="h-4 w-4" />
                  )}
                  <AlertTitle>
                    {validation.valid
                      ? `Valid strategy (${validation.class_name})`
                      : 'Validation failed'}
                  </AlertTitle>
                  <AlertDescription className="text-xs">
                    {validation.valid
                      ? validation.warnings.length > 0
                        ? validation.warnings.join(' ')
                        : `Ready to save as ${newName || validation.strategy_key}.py.`
                      : validation.errors.join(' ')}
                  </AlertDescription>
                </Alert>
              )}

              <div className="flex-1 flex flex-col gap-1.5 min-h-0">
                <Label>Python Strategy Code</Label>
                <div
                  data-testid="strategy-create-editor"
                  className="relative flex-1 min-h-[380px] rounded-md border overflow-hidden"
                >
                  <div className="absolute inset-0">
                    <PythonEditor
                      value={editorCode}
                      onChange={setEditorCode}
                      height="100%"
                      lineWrapping={false}
                    />
                  </div>
                </div>
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => void handleValidate()}
                  disabled={isValidating || busyKey !== null}
                >
                  {isValidating ? (
                    <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />
                  ) : (
                    <ShieldCheck className="mr-1.5 h-4 w-4" />
                  )}
                  Validate Code
                </Button>

                <Button type="submit" size="sm" disabled={busyKey !== null}>
                  {busyKey === 'strat-create' ? (
                    <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />
                  ) : (
                    <Save className="mr-1.5 h-4 w-4" />
                  )}
                  Create Strategy
                </Button>
              </div>
            </CardContent>
          </form>
        ) : (
          <>
            <CardHeader className="pb-3">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div>
                  <CardTitle className="text-base flex items-center gap-2">
                    <FileCode2 className="h-4 w-4" />
                    {sourceQuery.data?.label || selectedItem?.label || 'Strategy Source'}
                    {sourceQuery.data && (
                      <Badge variant={sourceQuery.data.builtin ? 'secondary' : 'default'}>
                        {sourceQuery.data.builtin ? 'Built-in (Read-Only)' : 'Custom (Editable)'}
                      </Badge>
                    )}
                  </CardTitle>
                  <CardDescription className="text-xs font-mono mt-1">
                    trading_engine/strategies/{selectedFile}
                    {sourceQuery.data?.class_name ? ` | class ${sourceQuery.data.class_name}` : ''}
                  </CardDescription>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  {sourceQuery.data?.builtin ? (
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={handleCloneCurrent}
                      disabled={busyKey !== null}
                    >
                      <Copy className="mr-1.5 h-3.5 w-3.5" />
                      Clone as Custom
                    </Button>
                  ) : (
                    <>
                      <div className="flex items-center gap-2 rounded-md border px-2.5 py-1">
                        <Switch
                          id="te-edit-enabled"
                          checked={editEnabled}
                          onCheckedChange={setEditEnabled}
                        />
                        <Label htmlFor="te-edit-enabled" className="text-xs cursor-pointer">
                          Enabled
                        </Label>
                      </div>
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => void handleValidate()}
                        disabled={isValidating || busyKey !== null}
                      >
                        <ShieldCheck className="mr-1.5 h-3.5 w-3.5" />
                        Validate
                      </Button>
                      <Button
                        size="sm"
                        onClick={() => void handleSaveEdit()}
                        disabled={busyKey !== null}
                      >
                        {busyKey === 'strat-update' ? (
                          <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Save className="mr-1.5 h-3.5 w-3.5" />
                        )}
                        Save Changes
                      </Button>
                    </>
                  )}
                </div>
              </div>
            </CardHeader>
            <CardContent className="flex-1 flex flex-col gap-3 min-h-0">
              {validation && (
                <Alert variant={validation.valid ? 'default' : 'destructive'}>
                  {validation.valid ? (
                    <CheckCircle2 className="h-4 w-4" />
                  ) : (
                    <AlertTriangle className="h-4 w-4" />
                  )}
                  <AlertTitle>
                    {validation.valid
                      ? `Valid strategy (${validation.class_name})`
                      : 'Validation failed'}
                  </AlertTitle>
                  <AlertDescription className="text-xs">
                    {validation.valid
                      ? 'Syntax and StrategyBase checks passed.'
                      : validation.errors.join(' ')}
                  </AlertDescription>
                </Alert>
              )}

              {sourceQuery.isLoading ? (
                <div className="flex-1 min-h-[480px] rounded-md bg-muted animate-pulse" />
              ) : (
                <div
                  data-testid="strategy-source-editor"
                  className="relative flex-1 min-h-[480px] rounded-md border overflow-hidden"
                >
                  <div className="absolute inset-0">
                    <PythonEditor
                      value={editorCode}
                      onChange={sourceQuery.data?.builtin ? undefined : setEditorCode}
                      readOnly={Boolean(sourceQuery.data?.builtin)}
                      height="100%"
                      lineWrapping={false}
                    />
                  </div>
                </div>
              )}
            </CardContent>
          </>
        )}
      </Card>

      {/* Delete confirmation */}
      <AlertDialog open={Boolean(deleteTarget)} onOpenChange={(o) => !o && setDeleteTarget(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete custom strategy {deleteTarget?.filename}?</AlertDialogTitle>
            <AlertDialogDescription>
              This permanently removes <span className="font-mono">{deleteTarget?.filename}</span>{' '}
              from <span className="font-mono">trading_engine/strategies/</span> and removes its
              entry from <span className="font-mono">settings.yaml</span>.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              onClick={(e) => {
                e.preventDefault()
                void handleConfirmDelete()
              }}
            >
              Delete Strategy
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}

import { Fragment, useEffect, useState } from 'react'
import {
  AlertCircle,
  BarChart3,
  ChevronDown,
  ChevronRight,
  FileSpreadsheet,
  Loader2,
  Search,
} from 'lucide-react'
import { api } from '../../api'
import TableLoader from '../../components/TableLoader'
import usePageTitle from '../../hooks/usePageTitle'

const ENV_OPTIONS = [
  { value: 'production', label: 'Live' },
  { value: 'sandbox', label: 'Test' },
  { value: 'all', label: 'All (Test + Live)' },
]

const KINDS = {
  customers: { label: 'Customer-wise', group: 'Customer', line: 'Product', groupSub: 'NTN / CNIC', lineSub: 'HS Code' },
  products: { label: 'Product-wise', group: 'Product', line: 'Customer', groupSub: 'HS Code', lineSub: 'NTN / CNIC' },
}

const money = (n) =>
  Number(n || 0).toLocaleString('en-PK', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const qty = (n) =>
  n === null || n === undefined ? '—' : Number(n).toLocaleString('en-PK', { maximumFractionDigits: 4 })

function Amounts({ row }) {
  return (
    <>
      <td className="num">{row.invoices}</td>
      <td className="num">{qty(row.quantity)}</td>
      <td className="num">{money(row.value)}</td>
      <td className="num">{money(row.tax)}</td>
      <td className="num">{money(row.discount)}</td>
      <td className="num strong">{money(row.total)}</td>
    </>
  )
}

// Customer-wise (which products each customer bought) and product-wise
// (which customers bought each product) sales, with totals and Excel export.
// Only invoices submitted to FBR count as sales.
export default function Reports() {
  usePageTitle('Reports')
  const [kind, setKind] = useState('customers')
  const [envFilter, setEnvFilter] = useState('production')
  const [qInput, setQInput] = useState('')
  const [q, setQ] = useState('')
  const [dateFrom, setDateFrom] = useState('')
  const [dateTo, setDateTo] = useState('')
  const [report, setReport] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [expanded, setExpanded] = useState(() => new Set()) // groups start collapsed
  const [exporting, setExporting] = useState(false)

  useEffect(() => {
    const t = setTimeout(() => setQ(qInput), 300)
    return () => clearTimeout(t)
  }, [qInput])

  function params() {
    const p = new URLSearchParams({ fbr_env: envFilter })
    if (q.trim()) p.set('q', q.trim())
    if (dateFrom) p.set('date_from', dateFrom)
    if (dateTo) p.set('date_to', dateTo)
    return p
  }

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setError('')
    api
      .get(`/api/reports/${kind}?${params()}`)
      .then((r) => {
        if (cancelled) return
        setReport(r)
        setExpanded(new Set())
      })
      .catch((e) => !cancelled && setError(e.message))
      .finally(() => !cancelled && setLoading(false))
    return () => {
      cancelled = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [kind, envFilter, q, dateFrom, dateTo])

  async function exportExcel() {
    setExporting(true)
    setError('')
    try {
      const resp = await api.getRaw(`/api/reports/${kind}/export?${params()}`)
      const blob = await resp.blob()
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `${kind === 'customers' ? 'customer' : 'product'}_wise_report_${new Date()
        .toISOString()
        .slice(0, 10)}.xlsx`
      a.click()
      URL.revokeObjectURL(url)
    } catch (e) {
      setError(e.message)
    } finally {
      setExporting(false)
    }
  }

  function toggle(i) {
    setExpanded((prev) => {
      const next = new Set(prev)
      if (next.has(i)) next.delete(i)
      else next.add(i)
      return next
    })
  }

  const k = KINDS[kind]
  const groups = report?.groups || []
  const allExpanded = groups.length > 0 && expanded.size === groups.length
  const filtersActive = q.trim() !== '' || dateFrom !== '' || dateTo !== ''

  return (
    <div>
      <div className="page-header">
        <div>
          <h1 className="page-title">
            <BarChart3 size={22} /> Reports
          </h1>
          <p className="page-sub">
            See which products were sold to which customer, with totals. Only invoices submitted to
            FBR are counted.
          </p>
        </div>
        <div className="page-actions">
          <button
            type="button"
            className="btn btn-secondary"
            onClick={exportExcel}
            disabled={exporting || loading || groups.length === 0}
          >
            {exporting ? <Loader2 size={16} className="spin" /> : <FileSpreadsheet size={16} />}
            Export to Excel
          </button>
          <select value={envFilter} onChange={(e) => setEnvFilter(e.target.value)} aria-label="Show invoices for">
            {ENV_OPTIONS.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        </div>
      </div>

      {error && (
        <div className="alert error">
          <AlertCircle size={17} />
          <span>{error}</span>
        </div>
      )}

      <div className="card" style={{ marginBottom: '1.25rem' }}>
        <div className="row-actions" style={{ flexWrap: 'wrap', gap: '0.75rem' }}>
          <div className="seg-toggle report-tabs" role="tablist">
            {Object.entries(KINDS).map(([key, v]) => (
              <button
                key={key}
                type="button"
                role="tab"
                aria-selected={kind === key}
                className={kind === key ? 'active' : ''}
                onClick={() => setKind(key)}
              >
                {v.label}
              </button>
            ))}
          </div>
          <div className="input-wrap" style={{ flex: '1 1 260px', maxWidth: 380 }}>
            <Search size={15} />
            <input
              value={qInput}
              onChange={(e) => setQInput(e.target.value)}
              placeholder="Search customer, NTN / CNIC, product, HS code…"
            />
          </div>
          <div className="row-actions" style={{ marginLeft: 'auto', gap: '0.75rem', flexWrap: 'wrap' }}>
            <label className="row-actions" style={{ gap: '0.4rem' }}>
              <span className="muted">From</span>
              <input
                type="date"
                value={dateFrom}
                max={dateTo || undefined}
                onChange={(e) => setDateFrom(e.target.value)}
              />
            </label>
            <label className="row-actions" style={{ gap: '0.4rem' }}>
              <span className="muted">To</span>
              <input
                type="date"
                value={dateTo}
                min={dateFrom || undefined}
                onChange={(e) => setDateTo(e.target.value)}
              />
            </label>
            {filtersActive && (
              <button
                type="button"
                className="btn btn-ghost btn-sm"
                onClick={() => {
                  setQInput('')
                  setQ('')
                  setDateFrom('')
                  setDateTo('')
                }}
              >
                Clear
              </button>
            )}
          </div>
        </div>
      </div>

      {loading && !report ? (
        <TableLoader label="report" />
      ) : groups.length === 0 ? (
        <div className="table-card">
          <div className="empty-state">
            <BarChart3 size={30} />
            <p>
              {filtersActive
                ? 'No sales match these filters.'
                : 'No submitted invoices yet for this selection.'}
            </p>
          </div>
        </div>
      ) : (
        <div className="table-card report-table" style={{ opacity: loading ? 0.6 : 1 }}>
          <div className="report-table-bar">
            <span className="muted">
              {report.totals.groups} {k.group.toLowerCase()}
              {report.totals.groups === 1 ? '' : 's'} · {report.totals.invoices} invoice
              {report.totals.invoices === 1 ? '' : 's'}
            </span>
            <button
              type="button"
              className="link-button"
              onClick={() => setExpanded(allExpanded ? new Set() : new Set(groups.map((_, i) => i)))}
            >
              {allExpanded ? 'Collapse all' : 'Expand all'}
            </button>
          </div>
          <div style={{ overflowX: 'auto' }}>
            <table>
              <thead>
                <tr>
                  <th>
                    {k.group} / {k.line}
                  </th>
                  <th>
                    {k.groupSub} / {k.lineSub}
                  </th>
                  <th>Unit</th>
                  <th className="num">Invoices</th>
                  <th className="num">Quantity</th>
                  <th className="num">Value excl. tax</th>
                  <th className="num">Tax</th>
                  <th className="num">Discount</th>
                  <th className="num">Total</th>
                </tr>
              </thead>
              <tbody>
                {groups.map((g, i) => {
                  const open = expanded.has(i)
                  return (
                    <Fragment key={i}>
                      <tr className="report-group" onClick={() => toggle(i)}>
                        <td>
                          <span className="report-group-name">
                            {open ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
                            {g.name || '(no name)'}
                          </span>
                        </td>
                        <td className="report-sub">{g.sub}</td>
                        <td className="report-uom">{g.uom}</td>
                        <Amounts row={g} />
                      </tr>
                      {open &&
                        g.lines.map((ln, j) => (
                          <tr key={j} className="report-line">
                            <td>{ln.name || '(no name)'}</td>
                            <td className="muted report-sub">{ln.sub}</td>
                            <td className="muted report-uom">{ln.uom}</td>
                            <Amounts row={ln} />
                          </tr>
                        ))}
                    </Fragment>
                  )
                })}
              </tbody>
              <tfoot>
                <tr className="report-total">
                  <td colSpan={2}>Grand total</td>
                  <td className="report-uom">{report.totals.uom}</td>
                  <Amounts row={report.totals} />
                </tr>
              </tfoot>
            </table>
          </div>
        </div>
      )}
    </div>
  )
}

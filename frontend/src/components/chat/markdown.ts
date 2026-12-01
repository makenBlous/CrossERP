import type { AgentCitation } from '@/agent/adapter'

export interface MarkdownBlock {
  type: 'paragraph' | 'list' | 'code' | 'table' | 'heading' | 'blockquote' | 'hr'
  text: string
  items: string[]
  ordered?: boolean
  level?: number
  language?: string
  headers?: string[]
  rows?: string[][]
}

export interface InlineToken {
  type: 'text' | 'bold' | 'code' | 'citation'
  text: string
  index?: number
  citation?: AgentCitation
}

function parseTableCells(line: string) {
  return line.trim().replace(/^\||\|$/g, '').split('|').map(cell => cell.trim())
}

function isTableSeparator(line: string) {
  const cells = line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|')

  return cells.length >= 2 && cells.every(cell => /^\s*:?-{3,}:?\s*$/.test(cell))
}

export function parseSafeMarkdown(source: string): MarkdownBlock[] {
  const lines = source.replaceAll('\r\n', '\n').split('\n')
  const blocks: MarkdownBlock[] = []
  let paragraph: string[] = []
  let list: string[] = []
  let listOrdered = false
  let code: string[] | null = null
  let language = ''

  const flushParagraph = () => {
    if (paragraph.length) {
      blocks.push({ type: 'paragraph', text: paragraph.join('\n'), items: [] })
      paragraph = []
    }
  }

  const flushList = () => {
    if (list.length) {
      blocks.push({ type: 'list', text: '', items: list, ordered: listOrdered })
      list = []
      listOrdered = false
    }
  }

  for (let index = 0; index < lines.length; index++) {
    const line = lines[index] ?? ''

    if (code) {
      if (line.startsWith('```')) {
        blocks.push({ type: 'code', text: code.join('\n'), items: [], language })
        code = null
        language = ''
      }
      else {
        code.push(line)
      }

      continue
    }

    const fence = line.match(/^```(\w*)$/)

    if (fence) {
      flushParagraph()
      flushList()
      code = []
      language = fence[1] ?? ''

      continue
    }

    if (/^\s*(?:---|\*\*\*|___)\s*$/.test(line)) {
      flushParagraph()
      flushList()
      blocks.push({ type: 'hr', text: '', items: [] })
      continue
    }

    const headingMatch = line.match(/^(#{1,4})[ \t]+(\S.*)$/)

    if (headingMatch) {
      flushParagraph()
      flushList()
      blocks.push({
        type: 'heading',
        level: headingMatch[1]?.length ?? 2,
        text: headingMatch[2]?.trim() ?? '',
        items: [],
      })
      continue
    }

    const quoteMatch = line.match(/^>\s?(.*)$/)

    if (quoteMatch) {
      flushParagraph()
      flushList()
      blocks.push({ type: 'blockquote', text: quoteMatch[1] ?? '', items: [] })
      continue
    }

    if (line.includes('|') && isTableSeparator(lines[index + 1] ?? '')) {
      flushParagraph()
      flushList()

      const headers = parseTableCells(line)
      const rows: string[][] = []

      index += 2

      while (index < lines.length && lines[index]?.includes('|') && lines[index]?.trim()) {
        rows.push(parseTableCells(lines[index] ?? ''))
        index++
      }

      blocks.push({ type: 'table', text: '', items: [], headers, rows })
      index--

      continue
    }

    const unorderedItem = line.match(/^\s*[-*] (.*)$/)

    if (unorderedItem) {
      flushParagraph()
      if (list.length && listOrdered)
        flushList()
      listOrdered = false
      list.push(unorderedItem[1] ?? '')

      continue
    }

    const orderedItem = line.match(/^[ \t]*\d+\.[ \t]+(\S.*)$/)

    if (orderedItem) {
      flushParagraph()
      if (list.length && !listOrdered)
        flushList()
      listOrdered = true
      list.push(orderedItem[1] ?? '')

      continue
    }

    if (!line.trim()) {
      flushParagraph()
      flushList()

      continue
    }

    if (list.length)
      flushList()

    paragraph.push(line)
  }

  if (code)
    blocks.push({ type: 'code', text: code.join('\n'), items: [], language })

  flushParagraph()
  flushList()

  return blocks
}

function findExplicitCitationIndices(source: string): Set<number> {
  const seen = new Set<number>()
  const re = /\[\^?(\d{1,3})\]|【(\d{1,3})】/g
  let match = re.exec(source)

  while (match !== null) {
    const num = Number(match[1] ?? match[2])
    if (Number.isInteger(num) && num > 0)
      seen.add(num)
    match = re.exec(source)
  }

  return seen
}

function candidateAnchorTerms(citation: AgentCitation): string[] {
  const terms: string[] = []
  const rawVal = citation.value.trim()
  if (rawVal.length >= 4 && !/^\d+(?:\.\d+)?$/.test(rawVal))
    terms.push(rawVal)

  if (citation.label) {
    const head = citation.label.split('·')[0]?.trim() ?? ''
    if (head.length >= 4)
      terms.push(head)
  }

  return terms
}

function injectSmartAnchorTokens(
  tokens: InlineToken[],
  citations: AgentCitation[],
  usedSmartIndices: Set<number>,
): InlineToken[] {
  if (citations.length === 0)
    return tokens

  const unreferenced = citations.filter(c => !usedSmartIndices.has(c.index))
  if (unreferenced.length === 0)
    return tokens

  const result: InlineToken[] = []

  for (const token of tokens) {
    if (token.type === 'citation' || token.text.length < 4) {
      result.push(token)
      continue
    }

    const segmentText = token.text
    let matchedCitation: AgentCitation | null = null
    let matchedEnd = -1

    for (const cite of unreferenced) {
      if (usedSmartIndices.has(cite.index))
        continue

      for (const term of candidateAnchorTerms(cite)) {
        const idx = segmentText.indexOf(term)
        if (idx >= 0) {
          matchedCitation = cite
          matchedEnd = idx + term.length
          break
        }
      }

      if (matchedCitation)
        break
    }

    if (matchedCitation && matchedEnd > 0) {
      usedSmartIndices.add(matchedCitation.index)

      const headText = segmentText.slice(0, matchedEnd)
      const tailText = segmentText.slice(matchedEnd)

      result.push({ ...token, text: headText })
      result.push({
        type: 'citation',
        text: `[${matchedCitation.index}]`,
        index: matchedCitation.index,
        citation: matchedCitation,
      })
      if (tailText.length > 0)
        result.push({ ...token, text: tailText })
    }
    else {
      result.push(token)
    }
  }

  return result
}

export function tokenizeInlineMarkdown(
  text: string,
  citations: AgentCitation[] = [],
  usedSmartIndices?: Set<number>,
): InlineToken[] {
  if (!text)
    return []

  const byIndex = new Map<number, AgentCitation>()
  for (const c of citations)
    byIndex.set(c.index, c)

  const pattern = /(`[^`]+`|\*\*[^*]+\*\*|\[\^?(\d{1,3})\]|【(\d{1,3})】)/g
  const tokens: InlineToken[] = []
  let lastIndex = 0
  let match = pattern.exec(text)

  while (match !== null) {
    if (match.index > lastIndex)
      tokens.push({ type: 'text', text: text.slice(lastIndex, match.index) })

    const raw = match[0]
    if (raw.startsWith('`') && raw.endsWith('`') && raw.length >= 2) {
      tokens.push({ type: 'code', text: raw.slice(1, -1) })
    }
    else if (raw.startsWith('**') && raw.endsWith('**') && raw.length >= 4) {
      tokens.push({ type: 'bold', text: raw.slice(2, -2) })
    }
    else {
      const idxNum = Number(match[2] ?? match[3])
      const found = byIndex.get(idxNum)
      if (found) {
        usedSmartIndices?.add(idxNum)
        tokens.push({ type: 'citation', text: `[${idxNum}]`, index: idxNum, citation: found })
      }
      else {
        tokens.push({ type: 'text', text: raw })
      }
    }

    lastIndex = match.index + raw.length
    match = pattern.exec(text)
  }

  if (lastIndex < text.length)
    tokens.push({ type: 'text', text: text.slice(lastIndex) })

  return usedSmartIndices
    ? injectSmartAnchorTokens(tokens, citations, usedSmartIndices)
    : tokens
}

export function createCitationRenderTracker(sourceText: string) {
  return findExplicitCitationIndices(sourceText)
}

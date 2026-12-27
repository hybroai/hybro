import { readdirSync, readFileSync } from 'fs'
import { join } from 'path'
import ts from 'typescript'
import { describe, expect, it } from 'vitest'

/** What draws a text button, or stands for one. */
const BUTTON = /^(?:Button|CopyButton|ConfirmDialog|AlertDialog|AlertDialog(?:Cancel|Action)|Questionnaire(?:Previous|Next|Submit))$/
/** Below each other, at every width. */
const column = (classes: string) => /\bflex-col\b(?!-)|\bspace-y-/.test(classes) && !/\bflex-row\b/.test(classes)

type Tag = ts.JsxOpeningElement | ts.JsxSelfClosingElement

/** The elements directly inside, also those that show only sometimes. */
function inside(node: ts.Node): Tag[] {
  if (ts.isJsxElement(node)) return [node.openingElement]
  if (ts.isJsxSelfClosingElement(node)) return [node]
  if (ts.isJsxFragment(node)) return node.children.flatMap(inside)
  if (ts.isJsxExpression(node)) return node.expression ? inside(node.expression) : []
  if (ts.isParenthesizedExpression(node)) return inside(node.expression)
  if (ts.isConditionalExpression(node)) return [...inside(node.whenTrue), ...inside(node.whenFalse)]
  return ts.isBinaryExpression(node) ? inside(node.right) : []
}

/** The lines of the elements that hold two text buttons and set the distance themselves. */
function ownRows(file: string, text: string): string[] {
  const source = ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  const found: string[] = []
  const visit = (node: ts.Node) => {
    if (ts.isJsxElement(node)) {
      const { tagName, attributes } = node.openingElement
      const buttons = node.children.flatMap(inside).filter(tag => BUTTON.test(tag.tagName.getText()) && !/size="icon/.test(tag.attributes.getText()))
      // A part of the app lays out its own children.
      const plain = /^[a-z]/.test(tagName.getText())
      if (buttons.length > 1 && plain && !column(attributes.getText())) {
        found.push(`${file}:${source.getLineAndCharacterOfPosition(node.getStart()).line + 1}`)
      }
    }
    ts.forEachChild(node, visit)
  }
  visit(source)
  return found
}

describe('text buttons beside each other', () => {
  it('stand in a ButtonRow, which keeps them apart', () => {
    const root = join(process.cwd(), 'src')
    const files = readdirSync(root, { recursive: true, encoding: 'utf8' }).filter(file => file.endsWith('.tsx') && !file.startsWith('app/(portal)/pricing/'))
    expect(files.length).toBeGreaterThan(100)
    expect(files.flatMap(file => ownRows(file, readFileSync(join(root, file), 'utf8')))).toEqual([])
  })

  it('are found in a plain element, also when one shows only sometimes', () => {
    expect(ownRows('a.tsx', '<div className="flex gap-2">{more ? <Button>Back</Button> : null}<Button>Save</Button></div>')).toEqual(['a.tsx:1'])
    expect(ownRows('a.tsx', '<div className="flex flex-col gap-2 sm:flex-row"><Button>Back</Button><Button>Save</Button></div>')).toEqual(['a.tsx:1'])
    expect(ownRows('a.tsx', '<div className="flex flex-col gap-2"><Button>Back</Button><Button>Save</Button></div>')).toEqual([])
    expect(ownRows('a.tsx', '<ButtonRow><Button>Back</Button><Button>Save</Button></ButtonRow>')).toEqual([])
    expect(ownRows('a.tsx', '<div><Button size="icon">x</Button><Button>Save</Button></div>')).toEqual([])
  })
})

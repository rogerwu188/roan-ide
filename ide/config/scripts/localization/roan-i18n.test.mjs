import { strict as assert } from 'node:assert'
import { readFileSync, readdirSync } from 'node:fs'
import { test } from 'node:test'
import ts from 'typescript-api'

function catalog(root, language) {
  const entries = new Map()
  function visit(value, path) {
    if (typeof value === 'string') {
      entries.set(path, value)
      return
    }
    for (const [key, child] of Object.entries(value)) {
      visit(child, path ? `${path}.${key}` : key)
    }
  }
  visit(JSON.parse(readFileSync(`${root}/i18n/locales/${language}.json`, 'utf8')), '')
  return entries
}

function placeholders(text) {
  return (text.match(/{{[^}]+}}/g) ?? []).sort()
}

for (const [root, locales] of Object.entries({
  'src/renderer/src': ['zh', 'ko', 'es', 'ja', 'zh-Hant'],
  'mobile/src': ['zh', 'ko', 'es']
})) {
  const english = catalog(root, 'en')
  for (const locale of locales) {
    test(`${root} ${locale} covers all English keys and preserves variables`, () => {
      const local = catalog(root, locale)
      for (const [key, source] of english) {
        const translation = local.get(key)
        assert.ok(translation?.trim() || (source.trim() === '' && local.has(key)), key)
        assert.deepEqual(placeholders(translation), placeholders(source), key)
      }
      // Some Spanish plural families have additional one/many forms.
      for (const [key, value] of local) {
        if (english.has(key)) {
          continue
        }
        const sibling = key.replace(/_(?:many|one)$/, '_other')
        assert.ok(locale === 'es' && english.has(sibling), key)
        assert.deepEqual(placeholders(value), placeholders(english.get(sibling)), key)
      }
    })
  }
}

const han = /\p{Script=Han}/u
const dictationConverter = 'src/shared/speech/dictation/traditional-chinese.ts'
// Protocol values, dictation data, prompts, language endonyms, and search aliases are not UI.
const nonUi = new Map([
  [dictationConverter, ['海里', '余', '餘', '斗', '只', '隻', '出', '戏', '齣', '周', '週', '丰']],
  ['src/main/persistence/profile-state/startup/profile-state-runtime-preflight.ts', ['雪 🐋']],
  ['src/shared/text/own-retained-string.ts', ['\ud800a\udfff\u0000\u6f22']],
  [
    'src/shared/native-chat/transcript/row-content/native-chat-text-reveal.ts',
    ['\u2e80-\ud7ff\uf900-\uffef']
  ],
  [
    'src/renderer/src/components/roan/roan-pool-view.ts',
    ['额度用尽', '未登录', '未安装', '离线', '已吊销', '可用']
  ],
  ['src/shared/i18n/ui-language.ts', ['中文（简体）', '繁體中文（台灣）', '日本語']],
  [
    'src/renderer/src/components/settings/appearance/appearance-search.ts',
    ['中文（简体）', '繁體中文（台灣）', '日本語', '语言', '語言', '言語']
  ],
  [
    'src/shared/speech/dictation/dictation-filler-words.ts',
    [String.raw`嗯+(?=\s*[，,、])|呃+|[额額]+`]
  ]
])

function* sources(directory) {
  for (const entry of readdirSync(directory, { withFileTypes: true })) {
    const path = `${directory}/${entry.name}`
    if (/^(?:node_modules|dist|__tests__|__fixtures__|fixtures|tests)$/.test(entry.name)) {
      continue
    }
    if (entry.isDirectory()) {
      yield* sources(path)
    } else if (/\.[cm]?[jt]sx?$/.test(path) && !/\.(?:spec|test|fixture)\./.test(path)) {
      yield path
    }
  }
}

test('desktop UI literals are localized and ROAN defaults match the English catalog', () => {
  const errors = []
  const english = catalog('src/renderer/src', 'en')
  for (const file of sources('src')) {
    const source = readFileSync(file, 'utf8')
    if (!source.includes('roan.') && !han.test(source) && !/\\u[\da-f]{4}/i.test(source)) {
      continue
    }
    const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true)
    function visit(node) {
      if (
        ts.isCallExpression(node) &&
        ts.isIdentifier(node.expression) &&
        ['t', 'translate', 'translateMain'].includes(node.expression.text)
      ) {
        const [key, fallback] = node.arguments
        if (key && ts.isStringLiteralLike(key) && key.text.startsWith('roan.')) {
          assert.ok(english.has(key.text), `${file} missing ${key.text}`)
          if (fallback && ts.isStringLiteralLike(fallback)) {
            assert.equal(fallback.text, english.get(key.text), `${file} ${key.text}`)
          }
        }
      }
      if (ts.isStringLiteralLike(node) || ts.isJsxText(node) || ts.isTemplateLiteralToken(node)) {
        const value = node.text
        const transliterationRules =
          file === dictationConverter &&
          ts.isNoSubstitutionTemplateLiteral(node) &&
          ts.isVariableDeclaration(node.parent) &&
          node.parent.name.getText(tree) === 'rules'
        const promptPattern =
          file === 'src/shared/agent-launch/startup/agent-prompt-injection.ts' &&
          ts.isTaggedTemplateExpression(node.parent) &&
          node.rawText ===
            String.raw`^\u25B8 (\d+) (?:lines|\u884C)\u30FB(\d+) (?:chars|\u5B57)\u30FB[^\n]*$`
        if (
          han.test(value) &&
          !promptPattern &&
          !transliterationRules &&
          (ts.isJsxText(node) ||
            ts.isJsxAttribute(node.parent) ||
            !nonUi.get(file)?.includes(value))
        ) {
          const { line } = tree.getLineAndCharacterOfPosition(node.getStart(tree))
          errors.push(`${file}:${line + 1} ${value.slice(0, 75)}`)
        }
      }
      ts.forEachChild(node, visit)
    }
    visit(tree)
  }
  assert.deepEqual(errors, [])
})

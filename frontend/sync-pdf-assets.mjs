import { cpSync, mkdirSync } from 'node:fs'

const dependency = new URL('./node_modules/pdfjs-dist/', import.meta.url)
const publicRoot = new URL('./public/pdfjs/', import.meta.url)
mkdirSync(publicRoot, { recursive: true })
for (const folder of ['cmaps', 'standard_fonts', 'wasm']) {
  cpSync(new URL(folder, dependency), new URL(folder, publicRoot), { recursive: true })
}

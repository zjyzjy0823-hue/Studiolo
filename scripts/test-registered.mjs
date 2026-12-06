// Run every declared frontend test group; preserve each group's own Node options.
import { readFileSync } from 'node:fs'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

const cwd = fileURLToPath(new URL('..', import.meta.url))
const { scripts } = JSON.parse(readFileSync(new URL('../package.json', import.meta.url)))
const names = Object.keys(scripts).filter(name => name.startsWith('test:')).sort()
if (!names.length || !process.env.npm_execpath) throw new Error('Run from the repository with npm test')
for (const name of names) {
  const run = spawnSync(process.execPath, [process.env.npm_execpath, 'run', name], { cwd, stdio: 'inherit' })
  if (run.error) throw run.error
  if (run.status !== 0) process.exit(run.status ?? 1)
}

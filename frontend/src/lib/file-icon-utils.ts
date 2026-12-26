import {
  FileSpreadsheet,
  FileText,
  FileCode,
  FileArchive,
  FileIcon,
  Presentation,
} from 'lucide-react'
import type { LucideIcon } from 'lucide-react'

interface FileIconConfig {
  icon: LucideIcon
}

const MIME_FILE_ICONS: [RegExp, FileIconConfig][] = [
  // Spreadsheets
  [/spreadsheetml|\.csv$|^text\/csv$/, { icon: FileSpreadsheet }],
  // Word docs
  [/wordprocessingml|msword/, { icon: FileText }],
  // Presentations
  [/presentationml|powerpoint/, { icon: Presentation }],
  // PDF
  [/^application\/pdf$/, { icon: FileText }],
  // Archives
  [/^application\/(zip|x-tar|gzip|x-7z|x-rar)/, { icon: FileArchive }],
  // JSON / XML / code
  [/^application\/(json|xml)$/, { icon: FileCode }],
  // Plain text / markdown / HTML
  [/^text\//, { icon: FileText }],
]

const EXT_FILE_ICONS: [RegExp, FileIconConfig][] = [
  [/\.(xlsx?|csv)$/i, { icon: FileSpreadsheet }],
  [/\.(docx?)$/i, { icon: FileText }],
  [/\.(pptx?)$/i, { icon: Presentation }],
  [/\.pdf$/i, { icon: FileText }],
  [/\.(zip|tar|gz|7z|rar)$/i, { icon: FileArchive }],
  [/\.(json|xml|ya?ml|toml)$/i, { icon: FileCode }],
  [/\.(txt|md|html?|csv)$/i, { icon: FileText }],
]

const DEFAULT_FILE_ICON: FileIconConfig = { icon: FileIcon }

/** Get a file-type-specific icon from MIME type and/or filename. */
export function getFileIcon(mimeType?: string, fileName?: string): FileIconConfig {
  if (mimeType) {
    for (const [pattern, config] of MIME_FILE_ICONS) {
      if (pattern.test(mimeType)) return config
    }
  }
  if (fileName) {
    for (const [pattern, config] of EXT_FILE_ICONS) {
      if (pattern.test(fileName)) return config
    }
  }
  return DEFAULT_FILE_ICON
}

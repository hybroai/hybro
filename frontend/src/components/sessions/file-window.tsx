'use client'

import { useState, type ReactElement } from 'react'
import { useQuery } from '@tanstack/react-query'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import {
  Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger,
} from '@/components/ui/dialog'
import { Skeleton } from '@/components/ui/skeleton'
import { useRoomFile } from '@/hooks/useRoomFile'
import { fetchRoomFileBlob } from '@/lib/api/files'
import { useAuth } from '@/lib/auth'
import { isTextFile, previewKind } from '@/lib/file-preview-policy'
import type { FileEntry } from '@/lib/session-conversation'
import { formatFileSize, formatMessageTime } from '@/lib/session-format'

function Preview({ file }: { file: FileEntry['file'] }) {
  const { getToken } = useAuth()
  const media = previewKind(file.mime_type, file.size_bytes)
  const isText = media === null && isTextFile(file.mime_type, file.size_bytes)
  const { objectUrl, error } = useRoomFile(file.file_id, media !== null)
  const text = useQuery({
    queryKey: ['file-text', file.file_id],
    queryFn: async ({ signal }) => (await fetchRoomFileBlob(file.file_id, getToken, signal)).text(),
    enabled: isText,
    retry: false,
    gcTime: 0,
  })

  if (!media && !isText) return <p className="text-sm">No preview for this kind of file. Download it to see it.</p>
  if (error || text.isError) return <p className="text-sm text-status-error">The file couldn&apos;t load. Try to download it.</p>
  if (text.data !== undefined) {
    // Text only, also for HTML: a file is never run as a page.
    return (
      <pre tabIndex={0} aria-label="Content" className="max-h-[60vh] overflow-auto rounded-lg bg-background p-3.5 font-mono text-xs leading-relaxed whitespace-pre-wrap wrap-anywhere">
        {text.data}
      </pre>
    )
  }
  if (!objectUrl) return <Skeleton className="h-24 w-full" />
  if (media === 'audio') return <audio controls src={objectUrl} aria-label={file.name} className="w-full" />
  if (media === 'video') return <video controls src={objectUrl} aria-label={file.name} className="max-h-[60vh] w-full" />
  // eslint-disable-next-line @next/next/no-img-element -- an object URL
  return <img src={objectUrl} alt={file.name} className="max-h-[60vh] w-fit max-w-full rounded-lg object-contain" />
}

/** A window with a file of the session, opened by its child. */
export function FileWindow({ entry: { file, by, at }, children }: { entry: FileEntry; children: ReactElement }) {
  const { download } = useRoomFile(file.file_id, false)
  const [downloading, setDownloading] = useState(false)
  const sent = at ? `${by} sent it at ${formatMessageTime(at, new Date().toDateString())}` : `${by} sent it`
  return (
    <Dialog>
      <DialogTrigger asChild>{children}</DialogTrigger>
      <DialogContent className="max-h-[calc(100dvh-24px)] grid-cols-[minmax(0,1fr)] overflow-y-auto">
        <DialogHeader>
          <DialogTitle className="pr-6 wrap-anywhere">{file.name}</DialogTitle>
          <DialogDescription>{`${sent}, ${formatFileSize(file.size_bytes)}`}</DialogDescription>
        </DialogHeader>
        <Preview file={file} />
        <DialogFooter>
          <DialogClose asChild><Button variant="secondary" size="console">Close</Button></DialogClose>
          <Button
            size="console"
            // Not `disabled`, which drops the keyboard focus.
            aria-disabled={downloading}
            className="aria-disabled:cursor-not-allowed aria-disabled:opacity-50"
            onClick={() => {
              if (downloading) return
              setDownloading(true)
              void download(file.name)
                .catch(() => toast.error(`Could not download ${file.name}`))
                .finally(() => setDownloading(false))
            }}
          >
            Download
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

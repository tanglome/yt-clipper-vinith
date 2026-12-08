import React, { useEffect, useState } from 'react'
import { useParams, useNavigate } from 'react-router-dom'
import api, { getClipDownloadUrl, getMediaUrl } from '../api/client'
import {
  Loader2,
  CheckCircle2,
  AlertCircle,
  Download,
  Edit3,
  Film,
  ArrowLeft,
  Server,
  Clock,
  Check,
  Timer,
} from 'lucide-react'
import SeoHead from '../components/SeoHead'

const PIPELINE_STEPS = [
  { key: 'download', label: 'Audio', statuses: ['download'] },
  { key: 'transcribe', label: 'Transcribe', statuses: ['transcribe'] },
  { key: 'highlights', label: 'Highlights', statuses: ['audio_energy', 'scenes', 'highlights'] },
  { key: 'section_download', label: 'HD Clips', statuses: ['section_download'] },
  { key: 'subtitles', label: 'Render 9:16', statuses: ['cut', 'reframe', 'subtitles', 'export'] },
  { key: 'completed', label: 'Ready', statuses: ['completed'] },
]

function getActiveStepIndex(status, failedStage) {
  const effective = status === 'failed' && failedStage ? failedStage : status
  if (effective === 'pending') return 0
  const idx = PIPELINE_STEPS.findIndex((s) => s.statuses.includes(effective))
  return idx >= 0 ? idx : 0
}

function formatElapsed(seconds) {
  const mins = Math.floor(seconds / 60)
  const secs = seconds % 60
  return mins > 0 ? `${mins}m ${secs}s` : `${secs}s`
}

export default function JobPage({ onOpenDonate }) {
  const { jobId } = useParams()
  const navigate = useNavigate()
  const [job, setJob] = useState(null)
  const [error, setError] = useState('')
  const [elapsedSec, setElapsedSec] = useState(0)
  const [nowMs, setNowMs] = useState(() => Date.now())

  useEffect(() => {
    let cancelled = false
    let intervalId = null

    const fetchStatus = async () => {
      try {
        const res = await api.get(`/jobs/${jobId}`)
        if (cancelled) return
        setJob(res.data)
        setNowMs(Date.now())
        setError('')
        if (res.data.status === 'completed' || res.data.status === 'failed') {
          if (intervalId) clearInterval(intervalId)
        }
      } catch (err) {
        if (cancelled) return
        setError(err.response?.data?.detail || 'Failed to fetch job status.')
        if (intervalId) clearInterval(intervalId)
      }
    }

    fetchStatus()
    intervalId = setInterval(fetchStatus, 1500)

    return () => {
      cancelled = true
      if (intervalId) clearInterval(intervalId)
    }
  }, [jobId])

  useEffect(() => {
    if (!job || job.status === 'completed' || job.status === 'failed') return
    const timer = setInterval(() => {
      setElapsedSec((prev) => prev + 1)
    }, 1000)
    return () => clearInterval(timer)
  }, [job?.status])

  // Live countdown tick for clip TTL after completion
  useEffect(() => {
    if (!job || job.status !== 'completed' || job.expired) return
    const timer = setInterval(() => {
      setNowMs(Date.now())
    }, 15000)
    return () => clearInterval(timer)
  }, [job?.status, job?.expired])

  if (error) {
    return (
      <>
        <SeoHead title={`Job ${jobId} | YT-Clipper`} path={`/job/${jobId}`} noindex />
        <div className="flex-1 flex flex-col items-center justify-center p-8 text-center">
          <AlertCircle className="text-red-500 w-12 h-12 mb-4" />
          <h3 className="text-xl font-bold mb-2">Error Occurred</h3>
          <p className="text-gray-400 mb-6">{error}</p>
          <button
            onClick={() => navigate('/')}
            className="px-6 py-3 bg-gray-800 hover:bg-gray-700 rounded-xl font-semibold transition flex items-center gap-2 cursor-pointer"
          >
            <ArrowLeft size={16} /> Back to Home
          </button>
        </div>
      </>
    )
  }

  if (!job) {
    return (
      <>
        <SeoHead title={`Processing Job ${jobId} | YT-Clipper`} path={`/job/${jobId}`} noindex />
        <div className="flex-1 flex flex-col items-center justify-center p-8 text-center text-gray-400">
          <Loader2 className="animate-spin w-8 h-8 text-red-500 mb-3" />
          Loading job pipeline status...
        </div>
      </>
    )
  }

  const pct = Math.max(0, Math.min(100, Number(job.progress || 0)))
  const activeStepIdx = getActiveStepIndex(job.status, job.failed_stage)
  const isDone = job.status === 'completed'
  const isFailed = job.status === 'failed'

  const remainingMinutes = job.expires_at
    ? Math.max(0, Math.ceil((Number(job.expires_at) * 1000 - nowMs) / 60000))
    : job.remaining_minutes ?? job.ttl_minutes ?? 60

  const isExpired = Boolean(
    job.expired || (isDone && job.expires_at && nowMs >= Number(job.expires_at) * 1000)
  )

  return (
    <>
      <SeoHead title={`Job ${jobId} (${pct}%) | YT-Clipper`} path={`/job/${jobId}`} noindex />
      <div className="flex-1 p-4 sm:p-6 md:p-10 max-w-6xl mx-auto w-full">
        <button
          onClick={() => navigate('/')}
          className="mb-5 sm:mb-6 inline-flex items-center gap-2 text-sm text-gray-400 hover:text-white transition cursor-pointer"
        >
          <ArrowLeft size={16} /> Back to Generator
        </button>

        {/* Progress Card */}
        <div className="bg-gray-900/80 border border-gray-800 rounded-2xl sm:rounded-3xl p-5 sm:p-8 shadow-2xl backdrop-blur-md mb-8 sm:mb-12">
          <div className="flex flex-col md:flex-row justify-between items-start md:items-center gap-4 mb-5 sm:mb-6">
            <div className="min-w-0 w-full md:w-auto">
              <div className="flex flex-wrap items-center gap-2.5 mb-1">
                <h2 className="text-xl sm:text-2xl font-bold">
                  {isExpired
                    ? 'Clip expired'
                    : isDone
                      ? 'Your Clips Are Ready'
                      : isFailed
                        ? 'Processing Failed'
                        : 'Creating Your Shorts'}
                </h2>
                <span className="px-2.5 py-0.5 rounded-full bg-white/5 border border-white/10 text-xs font-mono font-bold text-white">
                  {pct}% completed
                </span>
              </div>
              <p className="text-xs sm:text-sm text-gray-400 truncate max-w-full md:max-w-xl">
                URL: {job.url}
              </p>
            </div>

            <div className="flex items-center gap-2.5 shrink-0">
              {!isDone && !isFailed && (
                <div className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full bg-gray-800/80 border border-gray-700 text-xs text-gray-300 font-mono">
                  <Clock size={13} className="text-gray-400" />
                  {formatElapsed(elapsedSec)}
                </div>
              )}
              <div className="flex items-center gap-2 px-3.5 py-1.5 sm:px-4 sm:py-2 rounded-full bg-gray-800 border border-gray-700 text-xs sm:text-sm font-semibold uppercase tracking-wider">
                {isExpired ? (
                  <AlertCircle className="text-amber-400 w-4 h-4" />
                ) : isDone ? (
                  <CheckCircle2 className="text-green-500 w-4 h-4" />
                ) : isFailed ? (
                  <AlertCircle className="text-red-500 w-4 h-4" />
                ) : (
                  <Loader2 className="animate-spin text-yellow-500 w-4 h-4" />
                )}
                <span
                  className={
                    isExpired
                      ? 'text-amber-300'
                      : isDone
                        ? 'text-green-400'
                        : isFailed
                          ? 'text-red-400'
                          : 'text-yellow-400'
                  }
                >
                  {isExpired ? 'expired' : job.status}
                </span>
              </div>
            </div>
          </div>

          {/* Main Percentage Bar */}
          <div className="w-full bg-gray-800 rounded-full h-3.5 mb-3 overflow-hidden">
            <div
              className={`h-3.5 rounded-full transition-all duration-500 ${
                isExpired
                  ? 'bg-amber-500/70'
                  : isDone
                    ? 'bg-gradient-to-r from-green-500 to-emerald-400'
                    : isFailed
                      ? 'bg-red-600'
                      : 'bg-gradient-to-r from-red-500 via-rose-500 to-pink-500'
              }`}
              style={{ width: `${pct}%` }}
            />
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2 text-xs sm:text-sm mb-6">
            <span className="text-gray-200 font-medium">
              {isExpired
                ? 'Clip expired — temporary clip files were automatically removed.'
                : job.status_detail || (isDone ? 'All clips ready!' : 'Processing...')}
            </span>
            <span className="font-mono font-bold text-white tabular">
              {pct}% / 100%
            </span>
          </div>

          {/* 6-Step Visual Checklist */}
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5">
            {PIPELINE_STEPS.map((step, idx) => {
              const stepDone = isDone || idx < activeStepIdx
              const stepFailed = isFailed && idx === activeStepIdx
              const stepActive = !isDone && !isFailed && idx === activeStepIdx

              return (
                <div
                  key={step.key}
                  className={`flex items-center gap-2 px-3 py-2.5 rounded-xl border text-xs font-semibold transition ${
                    stepDone
                      ? 'bg-green-500/10 border-green-500/30 text-green-300'
                      : stepFailed
                        ? 'bg-red-500/15 border-red-500/40 text-red-300'
                        : stepActive
                          ? 'bg-yellow-500/10 border-yellow-500/40 text-yellow-200'
                          : 'bg-gray-950/50 border-white/5 text-gray-500'
                  }`}
                >
                  {stepDone ? (
                    <Check size={14} className="text-green-400 shrink-0" />
                  ) : stepFailed ? (
                    <AlertCircle size={14} className="text-red-400 shrink-0" />
                  ) : stepActive ? (
                    <Loader2 size={14} className="animate-spin text-yellow-400 shrink-0" />
                  ) : (
                    <span className="w-3.5 h-3.5 rounded-full border border-gray-600 text-[9px] flex items-center justify-center shrink-0">
                      {idx + 1}
                    </span>
                  )}
                  <span className="truncate">{step.label}</span>
                </div>
              )
            })}
          </div>

          {job.error && (
            <div className="mt-6 p-4 bg-red-950/80 border border-red-800 text-red-200 rounded-xl text-sm">
              {job.failed_stage && (
                <span className="font-semibold uppercase tracking-wide mr-2">
                  [{job.failed_stage}]
                </span>
              )}
              {job.error}
            </div>
          )}
        </div>

        {/* Expired State or Clips Grid */}
        {isDone && isExpired && (
          <div className="bg-gray-900/80 border border-amber-500/30 rounded-2xl sm:rounded-3xl p-6 sm:p-10 text-center max-w-2xl mx-auto">
            <div className="w-12 h-12 rounded-2xl bg-amber-500/15 border border-amber-500/30 flex items-center justify-center text-amber-400 mx-auto mb-4">
              <Timer size={24} />
            </div>
            <h3 className="text-xl sm:text-2xl font-bold text-white mb-2">Clip expired</h3>
            <p className="text-sm text-gray-400 mb-6">
              To save storage, generated clips are automatically deleted after{' '}
              {job.ttl_minutes || 60} minutes. Paste the YouTube URL again to generate fresh clips.
            </p>
            <button
              type="button"
              onClick={() => navigate('/')}
              className="px-6 py-3 rounded-xl bg-gradient-to-r from-red-600 to-rose-600 hover:from-red-500 hover:to-rose-500 font-bold text-white text-sm transition cursor-pointer"
            >
              Generate New Clips
            </button>
          </div>
        )}

        {isDone && !isExpired && (
          <div>
            {/* Retention Warning Banner */}
            <div className="mb-6 p-3.5 sm:p-4 rounded-2xl bg-amber-500/10 border border-amber-500/30 flex items-center gap-3 text-xs sm:text-sm text-amber-200">
              <Timer size={18} className="text-amber-400 shrink-0" />
              <span>
                <strong>Download now, clips are deleted in {remainingMinutes} minute{remainingMinutes === 1 ? '' : 's'}</strong>
              </span>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-3 sm:gap-4 mb-5 sm:mb-6">
              <div className="flex items-center gap-2.5 sm:gap-3">
                <Film className="text-red-500 shrink-0" size={22} />
                <h3 className="text-xl sm:text-2xl font-bold">
                  Generated Viral Clips ({job.clips.length})
                </h3>
              </div>
              {onOpenDonate && (
                <button
                  type="button"
                  onClick={onOpenDonate}
                  className="inline-flex items-center gap-2 px-4 py-2 rounded-xl bg-white/5 hover:bg-white/10 border border-white/10 text-xs font-semibold text-gray-200 transition cursor-pointer"
                >
                  <Server size={14} className="text-red-400" />
                  Like the clips? Buy Me a Server (Optional)
                </button>
              )}
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-5 sm:gap-6">
              {job.clips.map((clip) => {
                const clipExpired = Boolean(clip.expired || !clip.video_url)
                return (
                  <div
                    key={clip.id}
                    className="bg-gray-900/90 border border-gray-800 rounded-2xl sm:rounded-3xl overflow-hidden shadow-xl flex flex-col group hover:border-gray-700 transition"
                  >
                    <div className="aspect-[9/16] max-h-[68vh] sm:max-h-none bg-black relative flex items-center justify-center overflow-hidden">
                      {clipExpired ? (
                        <div className="p-6 text-center space-y-2">
                          <Timer className="mx-auto text-amber-400" size={28} />
                          <div className="font-bold text-white text-sm">Clip expired</div>
                          <p className="text-xs text-gray-400">This clip was removed after expiry.</p>
                        </div>
                      ) : (
                        <>
                          <video
                            src={getMediaUrl(clip.video_url)}
                            controls
                            className="w-full h-full object-contain"
                          />
                          <div className="absolute top-3 right-3 px-3 py-1 rounded-full bg-black/60 backdrop-blur-md border border-white/10 text-xs font-semibold text-white">
                            Score: {clip.score.toFixed(2)}
                          </div>
                        </>
                      )}
                    </div>

                    <div className="p-5 flex flex-col flex-1 justify-between gap-4">
                      <div>
                        <h4 className="font-bold text-base mb-1 text-white line-clamp-1">
                          {clip.title || 'Highlight Clip'}
                        </h4>
                        <p className="text-xs text-gray-400">
                          Duration: {Math.round(clip.end_time - clip.start_time)}s (
                          {Math.round(clip.start_time)}s - {Math.round(clip.end_time)}s)
                        </p>
                      </div>

                      {clipExpired ? (
                        <div className="pt-2 border-t border-gray-800 text-xs font-semibold text-amber-300 text-center">
                          Clip expired
                        </div>
                      ) : (
                        <div className="flex items-center gap-2 pt-2 border-t border-gray-800">
                          <button
                            onClick={() => navigate(`/clip/${clip.id}`)}
                            className="flex-1 py-2.5 px-4 bg-gray-800 hover:bg-gray-700 rounded-xl font-semibold text-sm transition flex items-center justify-center gap-2 cursor-pointer"
                          >
                            <Edit3 size={16} /> Edit
                          </button>
                          <a
                            href={getClipDownloadUrl(clip.id)}
                            className="flex-1 py-2.5 px-4 bg-gradient-to-r from-red-600 to-pink-600 hover:from-red-500 hover:to-pink-500 rounded-xl font-semibold text-sm text-center transition shadow-md shadow-red-600/30 flex items-center justify-center gap-2 cursor-pointer"
                            download
                          >
                            <Download size={16} /> Download
                          </a>
                        </div>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          </div>
        )}
      </div>
    </>
  )
}

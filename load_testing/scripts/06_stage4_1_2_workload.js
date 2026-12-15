/**
 * 06_stage4_1_2_workload.js
 * Stage 4.1.2 k6 performance, concurrency, stress, and recovery suite.
 *
 * Profiles (via PROFILE env var):
 *   - smoke:         1 VU, 5 iterations
 *   - low_load:      5 VUs, default 3m (override via DURATION)
 *   - moderate_load: 20 VUs, default 5m (override via DURATION)
 *   - high_load:     50 VUs, default 5m (override via DURATION)
 *   - stress:        100 VUs, default 5m (override via DURATION)
 *   - recovery:      baseline (5 VUs) -> peak (50 VUs) -> baseline (5 VUs)
 *
 * Safety invariant gate:
 *   When EXPECT_SEMANTIC_SERVING !== 'true' (default), enforces `semantic_hits_served: ['count==0']`.
 */

import http from 'k6/http'
import { check, sleep } from 'k6'
import { Counter, Trend } from 'k6/metrics'
import { BASE_URL, standardSummaryTrendStats } from '../config/test-profiles.js'
import { getClientHeaders, getAdminHeaders } from '../helpers/auth.js'
import {
  recordResponseMetrics,
  exactCacheHits,
  exactCacheMisses,
  bypassRequests,
  ineligibleRequests,
  invalidRequests,
  semanticHitsServed,
  exactHitLatency,
  cacheMissLatency,
  gatewayProcessingLatency,
} from '../helpers/metrics.js'
import { createPRNG, getWorkloadSeed, deterministicPick } from '../helpers/prng.js'

export {
  exactCacheHits,
  exactCacheMisses,
  bypassRequests,
  ineligibleRequests,
  invalidRequests,
  semanticHitsServed,
  exactHitLatency,
  cacheMissLatency,
  gatewayProcessingLatency,
}

export const semanticHitLatency = new Trend('semantic_hit_latency_ms', true)
export const recoveryBaselineLatency = new Trend('recovery_baseline_latency_ms', true)
export const recoveryPeakLatency = new Trend('recovery_peak_latency_ms', true)
export const recoveryPostLatency = new Trend('recovery_post_latency_ms', true)
export const recoveryPhaseErrors = new Counter('recovery_phase_errors')

const profileName = (__ENV.PROFILE || 'low_load').toLowerCase()
const expectSemantic = __ENV.EXPECT_SEMANTIC_SERVING === 'true'
const seed = getWorkloadSeed()

const durationByProfile = {
  low_load: __ENV.DURATION || '3m',
  moderate_load: __ENV.DURATION || '5m',
  high_load: __ENV.DURATION || '5m',
  stress: __ENV.DURATION || '5m',
}

const recBaselineDur = __ENV.REC_BASELINE_DURATION || '30s'
const recRampDur = __ENV.REC_RAMP_DURATION || '15s'
const recPeakDur = __ENV.REC_PEAK_DURATION || '45s'
const recPostDur = __ENV.REC_POST_DURATION || '30s'

function buildOptions() {
  const baseThresholds = {
    http_req_failed: [profileName === 'stress' ? 'rate<0.05' : 'rate<0.01'],
    http_req_duration: ['p(95)<1000', 'p(99)<2500'],
    invalid_requests: ['count==0'],
    semantic_hits_served: expectSemantic ? ['count>0'] : ['count==0'],
  }

  if (profileName === 'smoke') {
    return {
      vus: 1,
      iterations: 5,
      summaryTrendStats: standardSummaryTrendStats,
      thresholds: baseThresholds,
    }
  }
  if (profileName === 'recovery') {
    return {
      scenarios: {
        baseline_pre: {
          executor: 'constant-vus',
          vus: 5,
          duration: recBaselineDur,
          exec: 'runRecoveryBaseline',
          tags: { phase: 'baseline_pre' },
        },
        peak_load: {
          executor: 'ramping-vus',
          startTime: recBaselineDur,
          startVUs: 5,
          stages: [
            { duration: recRampDur, target: 50 },
            { duration: recPeakDur, target: 50 },
            { duration: recRampDur, target: 5 },
          ],
          exec: 'runRecoveryPeak',
          tags: { phase: 'peak' },
        },
        recovery_post: {
          executor: 'constant-vus',
          startTime: `${parseDurationSec(recBaselineDur) + 2 * parseDurationSec(recRampDur) + parseDurationSec(recPeakDur)}s`,
          vus: 5,
          duration: recPostDur,
          exec: 'runRecoveryPost',
          tags: { phase: 'recovery_post' },
        },
      },
      summaryTrendStats: standardSummaryTrendStats,
      thresholds: baseThresholds,
    }
  }

  const vusMap = {
    low_load: 5,
    moderate_load: 20,
    high_load: 50,
    stress: 100,
  }
  const targetVUs = vusMap[profileName] || 5
  const steadyDur = durationByProfile[profileName] || '3m'
  return {
    stages: [
      { duration: '5s', target: targetVUs },
      { duration: steadyDur, target: targetVUs },
      { duration: '5s', target: 0 },
    ],
    summaryTrendStats: standardSummaryTrendStats,
    thresholds: baseThresholds,
  }
}

function parseDurationSec(str) {
  const m = /^(\d+)(ms|s|m|h)$/.exec(String(str).trim())
  if (!m) return 30
  const n = parseInt(m[1], 10)
  if (m[2] === 's') return n
  if (m[2] === 'm') return n * 60
  if (m[2] === 'h') return n * 3600
  return Math.max(1, Math.ceil(n / 1000))
}

export const options = buildOptions()

const comparativeDataset = JSON.parse(open('../datasets/comparative_workload.json'))

const isolatedSemanticSeeds = [
  {
    seed: {
      prompt: 'Explain how to join employees and departments using SQL LEFT JOIN.',
      temperature: 0.0,
    },
    paraphrase: {
      prompt: 'Show how a SQL LEFT JOIN combines employees and departments rows.',
      temperature: 0.0,
    },
  },
  {
    seed: {
      prompt: 'Explain Python dict.get safe lookup without raising KeyError.',
      temperature: 0.0,
    },
    paraphrase: {
      prompt: 'How do I safely read optional keys from a Python dict avoiding KeyError?',
      temperature: 0.0,
    },
  },
]

export function setup() {
  invalidRequests.add(0)
  semanticHitsServed.add(0)
  const preAdmin = http.get(`${BASE_URL}/admin/metrics`, { headers: getAdminHeaders() })
  let preMetrics = {}
  if (preAdmin.status === 200) {
    try {
      preMetrics = preAdmin.json()
    } catch (e) {}
  }

  const warmupHeaders = Object.assign({}, getClientHeaders(), {
    'Content-Type': 'application/json',
  })
  const exactTargets = comparativeDataset.filter((item) => item.intent === 'exact_target')
  for (const item of exactTargets) {
    http.post(`${BASE_URL}/query`, JSON.stringify(item.payload), {
      headers: warmupHeaders,
      tags: { name: 'Warmup_Exact' },
    })
  }

  if (expectSemantic) {
    for (const pair of isolatedSemanticSeeds) {
      http.post(`${BASE_URL}/query`, JSON.stringify(pair.seed), {
        headers: warmupHeaders,
        tags: { name: 'Warmup_Semantic' },
      })
    }
  }

  return {
    startTime: Date.now(),
    seed,
    profileName,
    expectSemantic,
    preMetrics,
  }
}

function executeIteration(data, phaseTrend = null) {
  const prng = createPRNG(data.seed + __VU * 10007 + __ITER * 31)
  if (data.expectSemantic && __ITER % 3 === 0) {
    const pair = isolatedSemanticSeeds[__ITER % isolatedSemanticSeeds.length]
    const res = http.post(`${BASE_URL}/query`, JSON.stringify(pair.paraphrase), {
      headers: getClientHeaders(),
      tags: { name: 'Stage412_Semantic_Paraphrase' },
    })
    check(res, { 'semantic status 200': (r) => r.status === 200 })
    if (res.status >= 400) {
      invalidRequests.add(1)
      if (phaseTrend) recoveryPhaseErrors.add(1)
    } else {
      try {
        const body = res.json()
        if (body && body.cached && body.cache_type === 'semantic') {
          semanticHitsServed.add(1)
          semanticHitLatency.add(res.timings.duration)
        } else {
          recordResponseMetrics(res, { intent: 'semantic_paraphrase', payload: pair.paraphrase })
        }
      } catch (e) {}
    }
    if (phaseTrend) phaseTrend.add(res.timings.duration)
    sleep(0.05)
    return
  }

  const item = deterministicPick(comparativeDataset, prng)
  let payload = item.payload
  if (item.intent === 'unique_miss') {
    payload = Object.assign({}, item.payload, {
      prompt: `${item.payload.prompt} [s412-${data.profileName}-${__VU}-${__ITER}-${Date.now()}]`,
    })
  }
  const res = http.post(`${BASE_URL}/query`, JSON.stringify(payload), {
    headers: getClientHeaders(),
    tags: { name: `Stage412_${item.intent}` },
  })
  check(res, { 'status 200': (r) => r.status === 200 })
  if (res.status >= 400 && phaseTrend) recoveryPhaseErrors.add(1)
  recordResponseMetrics(res, {
    intent: item.intent,
    isBypass: item.intent === 'bypass',
    isIneligible: item.intent === 'ineligible',
    payload,
  })
  if (phaseTrend) phaseTrend.add(res.timings.duration)
  sleep(0.05)
}

export default function (data) {
  executeIteration(data)
}

export function runRecoveryBaseline(data) {
  executeIteration(data, recoveryBaselineLatency)
}

export function runRecoveryPeak(data) {
  executeIteration(data, recoveryPeakLatency)
}

export function runRecoveryPost(data) {
  executeIteration(data, recoveryPostLatency)
}

export function teardown(data) {
  const postAdmin = http.get(`${BASE_URL}/admin/metrics`, { headers: getAdminHeaders() })
  if (postAdmin.status === 200) {
    try {
      const preAgg = (data.preMetrics && (data.preMetrics.aggregate || data.preMetrics)) || {}
      const postJson = postAdmin.json()
      const postAgg = postJson.aggregate || postJson
      const preReq = preAgg.request_and_cache || {}
      const postReq = postAgg.request_and_cache || {}
      const preSf = preAgg.singleflight || {}
      const postSf = postAgg.singleflight || {}
      console.log(
        `[Stage4.1.2 k6:${data.profileName}] delta_requests=${(postReq.total_authenticated_requests || 0) - (preReq.total_authenticated_requests || 0)} delta_exact_hits=${(postReq.exact_cache_hits || 0) - (preReq.exact_cache_hits || 0)} delta_semantic_hits=${(postReq.semantic_cache_hits || 0) - (preReq.semantic_cache_hits || 0)} delta_provider_calls=${(postReq.provider_calls || 0) - (preReq.provider_calls || 0)} delta_sf_coalesced=${(postSf.coalesced_followers || 0) - (preSf.coalesced_followers || 0)}`
      )
    } catch (e) {}
  }
}

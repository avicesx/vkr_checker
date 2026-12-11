import { useEffect, useRef, useState } from 'react';
import { skipToken } from '@reduxjs/toolkit/query';
import { useCreateCheckMutation, useGetCheckQuery } from '../../entities/check/api';
import type { CheckStatus } from '../../entities/check/types';
import type { CheckInput, CheckResult, Stage } from './model';
import { apiErrorMessage } from '../../shared/api/errors';
import { isMockApi } from '../../shared/api/baseApi';
import { buildCheckForm, presentCheck } from './submission';

type State = { status: 'idle' | 'running' | 'waiting' | 'success' | 'error'; stage: Stage; progress?: number; id?: string; createdAt?: string; error?: string; result?: CheckResult };
const initial: State = { status: 'idle', stage: 'uploading' };
export function useCheck(simulateError = false) {
  const [id, setId] = useState<string>();
  const [watching, setWatching] = useState(true);
  const [state, setState] = useState<State>(initial);
  const [createCheck, mutation] = useCreateCheckMutation();
  const pending = useRef<ReturnType<typeof createCheck> | null>(null);
  const generation = useRef(0);
  const waiting = state.status === 'waiting';
  const query = useGetCheckQuery(id ?? skipToken, { pollingInterval: waiting && watching ? (isMockApi ? 500 : 3000) : 0 });
  useEffect(() => () => { generation.current++; pending.current?.abort(); }, []);
  function apply(data: CheckStatus) {
    setState(presentCheck(data, isMockApi));
  }
  useEffect(() => {
    if (!id || !waiting) return;
    if (query.error) {
      setState(previous => ({ ...previous, status: 'error', error: apiErrorMessage(query.error) }));
      return;
    }
    if (query.currentData) apply(query.currentData);
  }, [id, query.currentData, query.error, waiting]);
  function reset() {
    generation.current++;
    pending.current?.abort(); pending.current = null;
    setId(undefined); mutation.reset(); setWatching(true); setState(initial);
  }
  function refresh() {
    if (!id) return;
    setState(previous => ({ ...previous, status: 'waiting', error: undefined }));
    void query.refetch();
  }
  async function start(input: CheckInput) {
    if (pending.current || waiting || state.status === 'running') return;
    const current = ++generation.current;
    const body = buildCheckForm(input);
    setId(undefined); setWatching(true); setState({ ...initial, status: 'running' });
    const request = createCheck({ body, simulateError }); pending.current = request;
    try {
      const created = await request.unwrap();
      if (generation.current === current) { setId(created.id); apply(created); }
    } catch (error) {
      if (generation.current === current) setState({ ...initial, status: 'error', error: apiErrorMessage(error) });
    } finally {
      request.reset();
      if (pending.current === request) pending.current = null;
    }
  }
  function toggleWatching() {
    if (state.status === 'error') { setWatching(true); refresh(); }
    else setWatching(value => !value);
  }
  return { state, start, reset, refresh, watching, toggleWatching, refreshing: query.isFetching };
}

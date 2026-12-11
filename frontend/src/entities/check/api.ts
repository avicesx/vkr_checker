import { baseApi, isMockApi } from '../../shared/api/baseApi';
import type { CheckStatus } from './types';
export const checkApi = baseApi.injectEndpoints({ endpoints: build => ({
  createCheck: build.mutation<CheckStatus, { body: FormData; simulateError: boolean }>({
    query: ({ body, simulateError }) => ({ url: 'checks', method: 'POST', body,
      headers: isMockApi && simulateError ? new Headers({ 'X-Demo-Fail': 'true' }) : undefined }),
  }),
  getCheck: build.query<CheckStatus, string>({ query: id => `checks/${encodeURIComponent(id)}`, keepUnusedDataFor: 0 }),
}) });
export const { useCreateCheckMutation, useGetCheckQuery } = checkApi;

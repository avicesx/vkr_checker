import { createApi, fetchBaseQuery } from '@reduxjs/toolkit/query/react';
import { mockBaseQuery } from './mockBaseQuery';
export const isMockApi = import.meta.env.VITE_USE_MOCKS === 'true';
export const baseApi = createApi({
  reducerPath: 'api',
  baseQuery: isMockApi ? mockBaseQuery : fetchBaseQuery({ baseUrl: import.meta.env.VITE_API_URL || '/api/v1/', timeout: 60_000 }),
  tagTypes: ['University'], endpoints: () => ({}),
});

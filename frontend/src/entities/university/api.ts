import { baseApi } from '../../shared/api/baseApi';
import type { University } from './types';
import { universities } from '../../data/catalog';
export const universityApi = baseApi.injectEndpoints({ endpoints: build => ({
  getUniversities: build.query<University[], void>({
    queryFn: () => ({ data: universities }), providesTags: ['University'], keepUnusedDataFor: 300,
  }),
}) });
export const { useGetUniversitiesQuery } = universityApi;

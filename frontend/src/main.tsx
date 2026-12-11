import React from 'react';
import { AppProviders } from './app/providers';
import { createRoot } from 'react-dom/client';
import { CheckPage } from './features/check/CheckPage';
import './shared/styles.css';
createRoot(document.getElementById('root')!).render(<React.StrictMode><AppProviders><CheckPage /></AppProviders></React.StrictMode>);

import React from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';
import { Sidebar } from './App';
import { ErrorBoundary } from './ErrorBoundary';

createRoot(document.getElementById('root')!).render(<ErrorBoundary><Sidebar /></ErrorBoundary>);

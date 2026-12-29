import { DemoRadioApp } from './DemoRadioApp';
import { LiveRadioApp } from './LiveRadioApp';

function isDemoRoute(): boolean {
  if (typeof window === 'undefined') return false;
  const path = window.location.pathname;
  const params = new URLSearchParams(window.location.search);
  return path === '/demo' || path.startsWith('/demo/') || params.get('demo') === '1';
}

export function App() {
  return isDemoRoute() ? <DemoRadioApp /> : <LiveRadioApp />;
}

export default App;

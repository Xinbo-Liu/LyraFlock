/** 在唯一 DOM 根挂载工作台应用。 */
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';

import './styles.css';
import { App } from './App';

const root = document.getElementById('root');
if (root === null) throw new Error('工作台缺少页面挂载节点，无法显示界面。');

createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>
);

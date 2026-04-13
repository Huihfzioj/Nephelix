import React from 'react';
import { Outlet } from 'react-router-dom';
import { Navbar } from './Navbar';

export const Layout: React.FC = () => (
  <div className="flex flex-col h-screen">
    <Navbar />
    <main className="flex-1 overflow-auto bg-gray-50">
      <div className="container-primary py-8">
        <Outlet />
      </div>
    </main>
  </div>
);

export default Layout;

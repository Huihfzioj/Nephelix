import React from 'react';
import { Link } from 'react-router-dom';

export const Navbar: React.FC = () => (
  <nav className="bg-white shadow-md">
    <div className="container mx-auto px-4 sm:px-6 lg:px-8 flex justify-between items-center h-16">
      <Link to="/" className="text-2xl font-bold text-blue-600">
        ☁️ Nephelix
      </Link>
      <div className="flex gap-4">
        <Link to="/" className="text-gray-600 hover:text-gray-900 font-medium">
          Dashboard
        </Link>
        <Link to="/new-deployment" className="text-gray-600 hover:text-gray-900 font-medium">
          New Pipeline
        </Link>
      </div>
    </div>
  </nav>
);

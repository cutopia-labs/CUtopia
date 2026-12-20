/** @jest-environment jsdom */
import React from 'react';
import { render, screen } from '@testing-library/react';

import CatalogFreshnessNotice from './CatalogFreshnessNotice';

const data = { catalogCheckedAt: 0, catalogSource: null };
jest.mock('mobx-react-lite', () => ({ observer: component => component }));
jest.mock('../../store', () => ({ useData: () => data }));
jest.mock(
  '../../styles/components/molecules/CatalogFreshnessNotice.module.scss',
  () => ({})
);

describe('CatalogFreshnessNotice', () => {
  it('renders nothing while the catalog is fresh', () => {
    data.catalogCheckedAt = Date.now();
    const { container } = render(<CatalogFreshnessNotice />);
    expect(container.innerHTML).toBe('');
  });

  it('shows the sync date and a CUSIS link during a source outage', () => {
    data.catalogCheckedAt = Date.now() - 16 * 24 * 3600 * 1000;
    data.catalogSource = {
      status: 'unavailable',
      reason: 'unreachable',
      since: new Date().toISOString(),
      lastAttemptAt: new Date().toISOString(),
    };
    render(<CatalogFreshnessNotice />);
    expect(screen.getByRole('status').textContent).toMatch(
      /currently unavailable/
    );
    expect(screen.getByText('Open CUSIS').getAttribute('href')).toBe(
      'https://cusis.cuhk.edu.hk/'
    );
  });
});

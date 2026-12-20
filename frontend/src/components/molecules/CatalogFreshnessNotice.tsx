import React, { FC } from 'react';
import { observer } from 'mobx-react-lite';
import clsx from 'clsx';
import { InfoOutlined } from '@mui/icons-material';

import { getCatalogFreshnessNotice } from '../../helpers/catalogFreshness';
import { useData } from '../../store';
import styles from '../../styles/components/molecules/CatalogFreshnessNotice.module.scss';

type Props = {
  className?: string;
};

const CatalogFreshnessNotice: FC<Props> = ({ className }) => {
  const data = useData();
  const notice = getCatalogFreshnessNotice(
    data.catalogCheckedAt,
    data.catalogSource
  );
  if (!notice) return null;
  return (
    <p role="status" className={clsx(styles.notice, className)}>
      <InfoOutlined fontSize="small" aria-hidden />
      <span>
        {notice}{' '}
        <a href="https://cusis.cuhk.edu.hk/" target="_blank" rel="noreferrer">
          Open CUSIS
        </a>
      </span>
    </p>
  );
};

export default observer(CatalogFreshnessNotice);

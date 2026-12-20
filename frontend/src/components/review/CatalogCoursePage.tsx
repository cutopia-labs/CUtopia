import { useEffect, useState } from 'react';
import { Button } from '@mui/material';
import Link from 'next/link';
import { useRouter } from 'next/router';

import { getCatalogCourse } from '../../helpers/catalog';
import { CourseInfo, ErrorCardMode } from '../../types';
import LoadingView from '../atoms/LoadingView';
import Page from '../atoms/Page';
import ErrorCard from '../molecules/ErrorCard';

import CoursePanel from './CoursePanel';

const CatalogCoursePage = ({ c }: { c?: CourseInfo }) => {
  const router = useRouter();
  const courseId =
    typeof router.query.courseId === 'string'
      ? router.query.courseId
      : c?.courseId || '';
  const [course, setCourse] = useState(c);
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (!courseId) return;
    let active = true;
    const refresh = async () => {
      try {
        const current = await getCatalogCourse(courseId);
        if (active && current) {
          setCourse(current as CourseInfo);
          setError('');
        } else if (active && !current && !c) {
          setError('Course data is temporarily unavailable. Please try again.');
        }
      } catch (error) {
        if (active) setError(error.message);
      }
    };
    void refresh();
    window.addEventListener('catalog-updated', refresh);
    return () => {
      active = false;
      window.removeEventListener('catalog-updated', refresh);
    };
  }, [courseId, c, attempt]);

  if (course && course.courseId === courseId) return <CoursePanel c={course} />;
  if (error)
    return (
      <Page>
        <div role="alert" className="column">
          <ErrorCard mode={ErrorCardMode.ERROR} caption={error} />
          <div className="center-row">
            <Button
              onClick={() => {
                setError('');
                setAttempt(value => value + 1);
              }}
            >
              Try again
            </Button>
            <Link href="/review" passHref>
              <Button component="a">Search courses</Button>
            </Link>
          </div>
        </div>
      </Page>
    );
  return <LoadingView loading />;
};

export default CatalogCoursePage;

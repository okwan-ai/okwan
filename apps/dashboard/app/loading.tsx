import { Skeleton, SkeletonRows } from "./_components/ui/skeleton";

/**
 * What a click shows at once while the next page reads the API: the
 * sidebar moves to it and the page holds its shape, title first. Without
 * it a click changed nothing on screen until every read was back, which
 * at the API's distance from its database was up to two seconds of a
 * page that looked as if the click had not been heard.
 */
export default function Loading() {
  return (
    <div aria-busy="true">
      <div className="mb-8 max-w-2xl">
        <Skeleton className="h-[38px] w-56 sm:h-[48px] sm:w-72 2xl:h-[54px]" />
        <Skeleton className="mt-3 h-4 w-full max-w-md" />
      </div>
      <SkeletonRows rows={5} cols={4} label="Loading the page" />
    </div>
  );
}

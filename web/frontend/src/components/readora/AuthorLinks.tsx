import { Link } from "@tanstack/react-router";

type AuthorLinksProps = {
  authors: string[];
  className?: string;
  linkClassName?: string;
};

export function AuthorLinks({ authors, className, linkClassName }: AuthorLinksProps) {
  if (authors.length === 0) return null;
  return (
    <span className={className}>
      {authors.map((name, index) => (
        <span key={`${name}-${index}`}>
          {index > 0 ? ", " : null}
          <Link
            to="/author/$authorName"
            params={{ authorName: name }}
            className={linkClassName}
          >
            {name}
          </Link>
        </span>
      ))}
    </span>
  );
}
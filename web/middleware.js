export default function middleware(request) {
  const url = new URL(request.url);
  if (url.hostname === 'live.limefinance.org') {
    return Response.redirect('https://www.limefinance.org/live', 308);
  }
}

export const config = {
  matcher: '/(.*)',
};

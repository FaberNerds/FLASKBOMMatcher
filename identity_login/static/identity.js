// A script that is told "sign in first" (401) takes the page to the sign-in, instead of showing an error.
(function () {
    const original = window.fetch;
    let leaving = false;
    window.fetch = async function (...args) {
        const response = await original.apply(this, args);
        if (response.status === 401 && !leaving && new URL(response.url).origin === location.origin) {
            leaving = true;
            location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search);
        }
        return response;
    };
})();

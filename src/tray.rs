//! The tray icon (votype/tray.py): a thin view of the daemon's status.
//!
//! Python's tray is an AyatanaAppIndicator3 item in a GTK main loop. This one is the same StatusNotifierItem on the
//! session bus, served by ksni: the same Id, Title, IconName per status, IconThemePath (the package's icons) and
//! menu (a disabled status line, a separator, Settings... and Quit). What GTK decides is kept as GTK does it: the
//! tray needs a display connection, and without one the daemon aborts with GTK's error (SIGTRAP), after binding its
//! socket; when the display connection is lost later, the daemon ends at once with exit code 1. As Python only
//! imports gi for the tray, the system libraries the tray uses (libX11 for the display, GIO to open the settings
//! page) are loaded with dlopen here, so the other commands and `--no-tray` never need them.

use std::ffi::{CStr, CString, c_char, c_int, c_void};
use std::sync::{Arc, mpsc};

use ksni::blocking::TrayMethods;
use ksni::menu::{MenuItem, StandardItem};

use crate::chinese::dlerror;
use crate::config::PRODUCT_NAME;
use crate::daemon::{self, Daemon, Status};
use crate::error::Error;
use crate::{logging, py};

/// The id the installed package has always registered (it was "votype-<channel>" and the installed package was
/// "production"); the shell's appindicator extension may remember the icon by it.
const INDICATOR_ID: &str = "votype-production";
const LOGGER: &str = "votype.tray";
/// The package's icon directory, relative to the binary: /usr/bin/votype -> /usr/share/votype/resources/icons.
const ICONS_DIR_FROM_BINARY: &str = "../share/votype/resources/icons";

fn icon(status: Status) -> (&'static str, &'static str) {
    match status {
        Status::Idle => ("mic-idle", "Idle"),
        Status::Recording => ("mic-recording", "Recording"),
        Status::Processing => ("mic-processing", "Processing"),
        Status::Polishing => ("mic-polishing", "Polishing"),
    }
}

/// The item ksni serves. `status` is None until the daemon's status listener first runs: the status line is
/// empty and the icon is mic-idle, as Python's indicator is created.
struct Item {
    status: Option<Status>,
    icons_dir: String,
    settings_page_url: String,
    gio: Arc<Gio>,
}

impl ksni::Tray for Item {
    /// A left click opens the menu, as it does on the AppIndicator item (which has no Activate method).
    const MENU_ON_ACTIVATE: bool = true;

    fn id(&self) -> String {
        INDICATOR_ID.to_string()
    }

    fn title(&self) -> String {
        PRODUCT_NAME.to_string()
    }

    fn icon_theme_path(&self) -> String {
        self.icons_dir.clone()
    }

    fn icon_name(&self) -> String {
        icon(self.status.unwrap_or(Status::Idle)).0.to_string()
    }

    fn menu(&self) -> Vec<MenuItem<Self>> {
        let status_line = self.status.map(|status| format!("{PRODUCT_NAME}: {}", icon(status).1)).unwrap_or_default();
        vec![
            StandardItem { label: status_line, enabled: false, ..Default::default() }.into(),
            MenuItem::Separator,
            StandardItem {
                label: "Settings...".to_string(),
                activate: Box::new(|item: &mut Item| item.open_settings()),
                ..Default::default()
            }
            .into(),
            StandardItem {
                label: "Quit".to_string(),
                activate: Box::new(|_: &mut Item| daemon::request_quit()),
                ..Default::default()
            }
            .into(),
        ]
    }
}

impl Item {
    /// Open the daemon's settings page in the default browser (Gio.AppInfo.launch_default_for_uri).
    fn open_settings(&self) {
        let url = self.settings_page_url.clone();
        let gio = Arc::clone(&self.gio);
        let _ = std::thread::Builder::new().name("open-settings".to_string()).spawn(move || {
            if let Err(message) = gio.launch_default_for_uri(&url) {
                logging::error(LOGGER, &format!("could not open the settings page in a browser: {message}"));
            }
        });
    }
}

/// Python's Tray(core, url): show the item and follow the daemon's status; the daemon's main loop is then
/// daemon::wait_for_termination_signal, which Quit ends too. Aborts the process as GTK does when there is no
/// display.
pub fn start(core: &Arc<Daemon>, settings_page_url: String) -> Result<(), Error> {
    let x11 = X11::load()?;
    let gio = Arc::new(Gio::load()?);
    let display = x11.open_display().unwrap_or_else(|| gtk_aborts_without_a_display());
    watch_display(x11, display);
    let item = Item { status: None, icons_dir: icons_dir(), settings_page_url, gio };
    let (statuses, received) = mpsc::channel::<Status>();
    // Registering on the bus and every update run on the tray's own thread: the daemon threads only queue the
    // status, as Python's GLib.idle_add hands it to the main loop.
    std::thread::Builder::new()
        .name("tray".to_string())
        .spawn(move || serve_item(item, &received))
        .map_err(|err| Error::Os(py::OsError::from_io(&err, None)))?;
    core.add_status_listener(Box::new(move |status| {
        let _ = statuses.send(status);
    }));
    Ok(())
}

fn icons_dir() -> String {
    let binary = std::env::current_exe().map(|path| path.to_string_lossy().into_owned()).unwrap_or_default();
    py::normpath(&format!("{}/{ICONS_DIR_FROM_BINARY}", py::parent(&binary)))
}

/// The tray thread: the item on the session bus, then each status change. Without a StatusNotifierWatcher the
/// item waits for one, as libayatana does; without a session bus there is no item and the daemon runs on, as
/// Python's does (libayatana only warns).
fn serve_item(item: Item, statuses: &mpsc::Receiver<Status>) {
    let handle = match item.assume_sni_available(true).spawn() {
        Ok(handle) => handle,
        Err(err) => {
            logging::warning(LOGGER, &format!("no tray icon: {err}"));
            return;
        }
    };
    for status in statuses {
        handle.update(|item: &mut Item| item.status = Some(status));
    }
}

/// What GTK does when a widget is made with no display connection: g_error ("Can't create a GtkStyleContext
/// without a display connection"), which prints GLib's error line and stops the process with SIGTRAP.
fn gtk_aborts_without_a_display() -> ! {
    let program = std::env::args().next().unwrap_or_default();
    let program = program.rsplit('/').next().unwrap_or_default().to_string();
    let line = format!("\n({program}:{}): Gtk-ERROR **: {}: Can't create a GtkStyleContext without a display connection\n",
                       std::process::id(), glib_log_time());
    logging::log_raw(&line);
    // SAFETY: restore the default action of SIGTRAP, then raise it (G_BREAKPOINT).
    unsafe {
        libc::signal(libc::SIGTRAP, libc::SIG_DFL);
        libc::raise(libc::SIGTRAP);
        libc::_exit(133)
    }
}

/// GLib's log time: "HH:MM:SS.mmm", local time.
fn glib_log_time() -> String {
    let (tm, millis) = logging::local_now();
    format!("{:02}:{:02}:{:02}.{millis:03}", tm.tm_hour, tm.tm_min, tm.tm_sec)
}

// --- system libraries, opened as gi opens them ---------------------------------------------------------------

/// dlopen(name) and the named symbols; an ImportError (as a missing gi library is to Python) when either fails.
fn load(name: &str, symbols: &[&str]) -> Result<Vec<*mut c_void>, Error> {
    let c_name = CString::new(name).expect("no NUL");
    // SAFETY: a valid NUL-terminated name.
    let library = unsafe { libc::dlopen(c_name.as_ptr(), libc::RTLD_NOW | libc::RTLD_GLOBAL) };
    if library.is_null() {
        return Err(Error::unexpected("ImportError", dlerror()));
    }
    symbols
        .iter()
        .map(|symbol| {
            let c_symbol = CString::new(*symbol).expect("no NUL");
            // SAFETY: a handle from dlopen and a valid NUL-terminated name.
            let address = unsafe { libc::dlsym(library, c_symbol.as_ptr()) };
            if address.is_null() { Err(Error::unexpected("ImportError", dlerror())) } else { Ok(address) }
        })
        .collect()
}

type Display = *mut c_void;

/// The Xlib calls GDK's X11 backend makes to hold its display connection.
struct X11 {
    open_display: unsafe extern "C" fn(*const c_char) -> Display,
    connection_number: unsafe extern "C" fn(Display) -> c_int,
    pending: unsafe extern "C" fn(Display) -> c_int,
    next_event: unsafe extern "C" fn(Display, *mut c_void) -> c_int,
    set_io_error_handler: unsafe extern "C" fn(Option<unsafe extern "C" fn(Display) -> c_int>) -> *mut c_void,
}

impl X11 {
    fn load() -> Result<X11, Error> {
        let symbols = load("libX11.so.6", &["XOpenDisplay", "XConnectionNumber", "XPending", "XNextEvent",
                                             "XSetIOErrorHandler"])?;
        // SAFETY: Xlib's functions with these signatures (Xlib.h).
        unsafe {
            Ok(X11 {
                open_display: std::mem::transmute::<*mut c_void, _>(symbols[0]),
                connection_number: std::mem::transmute::<*mut c_void, _>(symbols[1]),
                pending: std::mem::transmute::<*mut c_void, _>(symbols[2]),
                next_event: std::mem::transmute::<*mut c_void, _>(symbols[3]),
                set_io_error_handler: std::mem::transmute::<*mut c_void, _>(symbols[4]),
            })
        }
    }

    /// XOpenDisplay($DISPLAY), as gtk_init_check opens the default display; None when there is none.
    fn open_display(&self) -> Option<Display> {
        // SAFETY: NULL means $DISPLAY.
        let display = unsafe { (self.open_display)(std::ptr::null()) };
        (!display.is_null()).then_some(display)
    }
}

/// GDK's X I/O error handler: the display connection is gone, so the process ends at once with exit code 1.
unsafe extern "C" fn display_lost(_display: Display) -> c_int {
    // SAFETY: _exit ends the process without running any other code.
    unsafe { libc::_exit(1) }
}

/// The display connection, read as GTK's main loop reads it, so that its loss ends the daemon as it ends Python's.
struct DisplayConnection {
    x11: X11,
    display: Display,
}

// SAFETY: the connection moves to the watching thread and is used there only.
unsafe impl Send for DisplayConnection {}

impl DisplayConnection {
    fn watch(self) {
        // SAFETY: Xlib calls on an open display, from this thread only; the event buffer is XEvent's size (long pad[24]).
        unsafe {
            (self.x11.set_io_error_handler)(Some(display_lost));
            let fd = (self.x11.connection_number)(self.display);
            let mut event = [0_i64; 24];
            loop {
                let mut poll = libc::pollfd { fd, events: libc::POLLIN, revents: 0 };
                if libc::poll(&mut poll, 1, -1) < 0 {
                    continue;
                }
                // XPending reads the connection: at end of file it calls the I/O error handler.
                while (self.x11.pending)(self.display) > 0 {
                    (self.x11.next_event)(self.display, event.as_mut_ptr().cast());
                }
            }
        }
    }
}

fn watch_display(x11: X11, display: Display) {
    let connection = DisplayConnection { x11, display };
    let _ = std::thread::Builder::new().name("display".to_string()).spawn(move || connection.watch());
}

#[repr(C)]
struct GError {
    domain: u32,
    code: c_int,
    message: *const c_char,
}

/// g_app_info_launch_default_for_uri from GIO.
struct Gio {
    launch_default_for_uri: unsafe extern "C" fn(*const c_char, *mut c_void, *mut *mut GError) -> c_int,
    error_free: unsafe extern "C" fn(*mut GError),
}

impl Gio {
    fn load() -> Result<Gio, Error> {
        let symbols = load("libgio-2.0.so.0", &["g_app_info_launch_default_for_uri", "g_error_free"])?;
        // SAFETY: GIO's and GLib's functions with these signatures (gappinfo.h, gerror.h).
        unsafe {
            Ok(Gio {
                launch_default_for_uri: std::mem::transmute::<*mut c_void, _>(symbols[0]),
                error_free: std::mem::transmute::<*mut c_void, _>(symbols[1]),
            })
        }
    }

    /// Launch the default application for `uri`; the GError's message when it fails.
    fn launch_default_for_uri(&self, uri: &str) -> Result<(), String> {
        let c_uri = CString::new(uri).map_err(|err| err.to_string())?;
        let mut error: *mut GError = std::ptr::null_mut();
        // SAFETY: a valid NUL-terminated URI, no launch context, a valid GError out pointer.
        let launched = unsafe { (self.launch_default_for_uri)(c_uri.as_ptr(), std::ptr::null_mut(), &mut error) };
        if launched != 0 {
            return Ok(());
        }
        if error.is_null() {
            return Err(String::new());
        }
        // SAFETY: a GError set by GIO, read once and freed once.
        unsafe {
            let message = CStr::from_ptr((*error).message).to_string_lossy().into_owned();
            (self.error_free)(error);
            Err(message)
        }
    }
}

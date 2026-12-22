package shares

import (
	"errors"
	"io/fs"
	"net/http"
	"strconv"
	"syscall"
	"time"

	"github.com/labstack/echo/v4"
	"github.com/tiredkangaroo/mechanicaldinosaurs/server"
)

// RegisterRoutes adds the endpoints the console manages shared folders with.
// vmExists returns an error if there is no VM with the given name.
func RegisterRoutes(api *echo.Group, store *Store, guests *GuestServer, vmExists func(name string) error) {
	describe := func(f *Folder) *server.SharedFolder {
		used, limit := f.Usage()
		return &server.SharedFolder{
			Enabled:   true,
			MaxBytes:  limit,
			UsedBytes: used,
			CreatedAt: f.settings.CreatedAt.Format(time.RFC3339),
			Mount:     guests.Mount(f),
		}
	}

	server.Handle(api, server.GetSharedFolderRequest, func(c echo.Context, _ struct{}) (*server.SharedFolder, error) {
		folder, err := store.Get(c.QueryParam("name"))
		if errors.Is(err, ErrNoFolder) {
			return &server.SharedFolder{}, nil
		}
		if err != nil {
			return nil, httpError(err)
		}
		return describe(folder), nil
	})

	server.Handle(api, server.SetSharedFolderRequest, func(_ echo.Context, req server.SetSharedFolderReq) (*server.SharedFolder, error) {
		if err := vmExists(req.Name); err != nil {
			return nil, server.ErrorResponse{Status: http.StatusNotFound, Message: err.Error()}
		}
		folder, err := store.Set(req.Name, req.MaxGiB)
		if err != nil {
			return nil, httpError(err)
		}
		return describe(folder), nil
	})

	server.Handle(api, server.DeleteSharedFolderRequest, func(_ echo.Context, req server.VMTargetReq) (*struct{}, error) {
		return nil, httpError(store.Delete(req.Name))
	})

	server.Handle(api, server.ListSharedFilesRequest, func(c echo.Context, _ struct{}) (*[]server.SharedFile, error) {
		folder, err := store.Get(c.QueryParam("name"))
		if err != nil {
			return nil, httpError(err)
		}
		entries, err := folder.List(c.QueryParam("path"))
		if err != nil {
			return nil, httpError(err)
		}
		files := make([]server.SharedFile, 0, len(entries))
		for _, e := range entries {
			file := server.SharedFile{Name: e.Name(), Type: "file", Size: e.Size(), ModifiedAt: e.ModTime().UTC().Format(time.RFC3339)}
			if e.IsDir() {
				file.Type, file.Size = "directory", 0
			}
			files = append(files, file)
		}
		return &files, nil
	})

	change := func(info server.StaticRequestInfo[server.SharedFileReq, struct{}], do func(*Folder, server.SharedFileReq) error) {
		server.Handle(api, info, func(_ echo.Context, req server.SharedFileReq) (*struct{}, error) {
			folder, err := store.Get(req.Name)
			if err != nil {
				return nil, httpError(err)
			}
			return nil, httpError(do(folder, req))
		})
	}
	change(server.MakeSharedDirectoryRequest, func(f *Folder, req server.SharedFileReq) error { return f.Mkdir(req.Path) })
	change(server.MoveSharedFileRequest, func(f *Folder, req server.SharedFileReq) error { return f.Move(req.Path, req.NewPath) })
	change(server.DeleteSharedFileRequest, func(f *Folder, req server.SharedFileReq) error { return f.Remove(req.Path) })

	api.GET(server.SharedFolderContentPath, func(c echo.Context) error {
		folder, err := store.Get(c.QueryParam("name"))
		if err != nil {
			return sendError(c, err)
		}
		file, info, err := folder.Open(c.QueryParam("path"))
		if err != nil {
			return sendError(c, err)
		}
		defer file.Close()
		h := c.Response().Header()
		h.Set("Content-Type", "application/octet-stream")
		h.Set("X-Content-Type-Options", "nosniff")
		http.ServeContent(c.Response(), c.Request(), "", info.ModTime(), file) // handles Range
		return nil
	})

	api.PUT(server.SharedFolderContentPath, func(c echo.Context) error {
		folder, err := store.Get(c.QueryParam("name"))
		if err != nil {
			return sendError(c, err)
		}
		offset, err1 := strconv.ParseInt(c.QueryParam("offset"), 10, 64)
		total, err2 := strconv.ParseInt(c.QueryParam("total"), 10, 64)
		if err1 != nil || err2 != nil {
			return c.JSON(400, map[string]string{"error": "offset and total must be whole numbers"})
		}
		received, err := folder.WriteChunk(c.QueryParam("path"), c.QueryParam("upload_id"), offset, total, c.Request().Body)
		if err != nil {
			return sendError(c, err)
		}
		return c.JSON(200, server.SharedFileUpload{Received: received, Complete: received == total})
	})
}

func sendError(c echo.Context, err error) error {
	status, message := errorStatus(err)
	return c.JSON(status, map[string]string{"error": message})
}

func httpError(err error) error {
	if err == nil {
		return nil
	}
	status, message := errorStatus(err)
	return server.ErrorResponse{Status: status, Message: message}
}

// errorStatus never includes a path on the host in the message.
func errorStatus(err error) (int, string) {
	message := err.Error()
	if pathErr := (*fs.PathError)(nil); errors.As(err, &pathErr) {
		message = pathErr.Err.Error()
	}
	switch {
	case errors.Is(err, ErrNoFolder):
		return http.StatusNotFound, "this VM has no shared folder"
	case errors.Is(err, fs.ErrNotExist):
		return http.StatusNotFound, "no such file or folder"
	case errors.Is(err, syscall.ENOTDIR):
		return http.StatusConflict, "part of the path is a file, not a folder"
	case errors.Is(err, fs.ErrExist):
		return http.StatusConflict, message
	case errors.Is(err, fs.ErrInvalid):
		return http.StatusBadRequest, message
	case errors.Is(err, ErrFull), errors.Is(err, syscall.ENOSPC):
		return http.StatusInsufficientStorage, message
	}
	return http.StatusInternalServerError, message
}

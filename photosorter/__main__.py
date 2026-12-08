from .tui import main

# The guard matters: worker processes re-import this module and must not start the interface.
if __name__ == "__main__":
    main()
